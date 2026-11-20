"""What is waiting, counted for whoever may handle it."""

from django.db import connection
from django.test import TestCase
from django.test.utils import CaptureQueriesContext
from django.urls import reverse

from fedi.models import FediReport
from moderation.models import Capability
from users.models import SignUpRequest

from .harness import a_role, a_superuser, staff


def a_report(n: int, *, resolved: bool = False) -> FediReport:
    from django.utils import timezone

    return FediReport.objects.create(
        account=f"https://peer.example/users/u{n}",
        ap_id=f"https://example.com/actor/flags/{n}",
        resolved_at=timezone.now() if resolved else None,
    )


class WaitingTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        for n in range(3):
            a_report(n)
        a_report(9, resolved=True)
        SignUpRequest.objects.create(username="newcomer", email="n@example.com", password="x")

    def test_each_queue_is_counted_for_whoever_handles_it(self):
        self.client.force_login(a_superuser())

        page = self.client.get(reverse("moderation_home"))

        counted = {queue["key"]: queue["count"] for queue in page.context["waiting"]}
        self.assertEqual(counted, {"reports": 3, "held": 0, "appeals": 0, "sign_ups": 1})
        self.assertContains(page, "open reports")

    def test_a_queue_the_role_does_not_handle_is_not_counted(self):
        reporter = staff(
            "mod", a_role("Mods", 10, Capability.VIEW_DASHBOARD, Capability.MANAGE_REPORTS)
        )
        self.client.force_login(reporter)

        page = self.client.get(reverse("moderation_home"))

        self.assertEqual([queue["key"] for queue in page.context["waiting"]], ["reports", "held"])
        self.assertNotContains(page, "sign-up request")

    def test_the_way_to_a_queue_is_offered_to_whoever_can_open_it(self):
        mod = staff("mod", a_role("Mods", 10, Capability.VIEW_DASHBOARD, Capability.MANAGE_REPORTS))
        self.client.force_login(mod)
        page = self.client.get(reverse("moderation_home"))
        self.assertContains(page, reverse("moderation_reports"))
        self.assertNotContains(page, reverse("moderation_sign_ups"))

        self.client.force_login(a_superuser())
        self.assertContains(
            self.client.get(reverse("moderation_home")), reverse("moderation_sign_ups")
        )

    def test_the_page_costs_the_same_however_much_is_waiting(self):
        self.client.force_login(a_superuser())
        self.client.get(reverse("moderation_home"))
        with CaptureQueriesContext(connection) as few:
            self.client.get(reverse("moderation_home"))
        for n in range(10, 30):
            a_report(n)
        with CaptureQueriesContext(connection) as many:
            self.client.get(reverse("moderation_home"))

        self.assertEqual(len(many), len(few))

    def test_what_waits_is_counted_on_its_tab_and_group_from_any_page(self):
        self.client.force_login(a_superuser())

        log = self.client.get(reverse("moderation_log"))
        reports = self.client.get(reverse("moderation_reports"))

        groups = {group["key"]: group["waiting"] for group in log.context["sections"]}
        self.assertEqual(groups, {"queues": 4, "accounts": 0, "server": 0, "monitoring": 0})
        tabs = {tab["key"]: tab["waiting"] for tab in reports.context["sections"][0]["tabs"]}
        self.assertEqual(tabs, {"home": 0, "reports": 3, "held": 0, "appeals": 0, "sign_ups": 1})
        self.assertRegex(reports.content.decode(), r'Reports <span class="quiet-badge">3</span>')
        self.assertNotRegex(reports.content.decode(), r'Held <span class="quiet-badge">')

    def test_a_queue_the_role_does_not_handle_adds_nothing_to_its_group(self):
        reporter = staff("mod", a_role("Mods", 10, Capability.MANAGE_REPORTS))
        self.client.force_login(reporter)

        page = self.client.get(reverse("moderation_reports"))

        self.assertEqual(page.context["sections"][0]["waiting"], 3)

    def test_the_waiting_page_counts_each_queue_once(self):
        self.client.force_login(a_superuser())

        with CaptureQueriesContext(connection) as asked:
            self.client.get(reverse("moderation_home"))

        counts = [
            query["sql"]
            for query in asked.captured_queries
            if "COUNT(" in query["sql"] and "fedi_fedireport" in query["sql"]
        ]
        self.assertEqual(len(counts), 1)
