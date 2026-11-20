"""How a staff alert reads, where it leads, when it is pushed, and when it goes."""

import json
from datetime import timedelta
from unittest.mock import patch

from django.test import TestCase, override_settings
from django.urls import reverse
from django.utils import timezone
from django.utils.safestring import SafeData

from connectors.webpush import Sent
from fedi.models import FediMute
from moderation.models import Capability
from moderation.tests.harness import a_role, a_superuser, staff
from notifications.alerts import sentence
from notifications.models import Notification, PushDevice
from notifications.push import payload_for, wanted, where_it_leads
from notifications.selectors import newest_worth_a_sound
from notifications.services import alert_handled, alert_staff, forget_handled_alerts
from notifications.tasks import deliver_push

from .harness import a_member

CAROL = "https://peer.example/users/carol"
CONFIGURED = {
    "WEBPUSH_PUBLIC_KEY": "a-public-key",
    "WEBPUSH_PRIVATE_KEY": "a-private-key",
    "WEBPUSH_CONTACT": "mailto:admin@example.com",
    "WEBPUSH_ENABLED": True,
    "ACTIVITYPUB_ENABLED": True,
    "ACTIVITYPUB_DOMAIN": "https://example.com",
    "ROOT_URLCONF": "moviebuff.urls",
}


def a_report_alert(recipients, n=1, name="Carol"):
    return alert_staff(
        recipients,
        kind=Notification.ALERT_REPORT,
        key=f"report:{n}",
        url=f"/moderation/reports/{n}/",
        who={"name": name, "handle": f"@{name.lower()}@peer.example"},
    )


@override_settings(**CONFIGURED)
class AlertLineTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        cls.root = a_superuser()
        cls.mod = staff("mod", a_role("Reports", 10, Capability.MANAGE_REPORTS))

    def setUp(self):
        self.client.force_login(self.root)

    def lines(self, **query):
        return self.client.get(reverse("notifications"), query).context["lines"]

    def test_one_report_names_its_account_and_opens_the_report(self):
        a_report_alert([self.root])

        response = self.client.get(reverse("notifications"))

        self.assertContains(response, "New report: Carol.")
        self.assertContains(response, 'href="/moderation/reports/1/"')
        self.assertContains(response, "Open in Administration")
        # A tab of its own, since the server has said something.
        self.assertContains(response, '?kind=moderators"')

    def test_new_members_in_a_pile_open_the_list_of_this_server_s_members(self):
        for n in (1, 2):
            alert_staff(
                [self.root],
                kind=Notification.ALERT_JOINED,
                key=f"joined:{n}",
                url=f"/moderation/accounts/local/m{n}/",
                who={"name": f"m{n}", "handle": f"@m{n}"},
            )

        (line,) = self.lines()

        self.assertEqual(line["subject_url"], reverse("moderation_accounts") + "?scope=local")

    def test_reports_in_one_afternoon_are_one_line_that_opens_the_queue(self):
        a_report_alert([self.root], n=1, name="Carol")
        a_report_alert([self.root], n=2, name="Dan")

        (line,) = self.lines()

        self.assertIn("New reports:", line["said"])
        self.assertIn("Dan", line["said"])
        self.assertIn("Carol", line["said"])
        self.assertEqual(line["subject_url"], reverse("moderation_reports"))

    def test_several_reports_about_one_account_name_it_once(self):
        a_report_alert([self.root], n=1, name="Carol")
        a_report_alert([self.root], n=2, name="Carol")

        (line,) = self.lines()

        self.assertEqual(line["said"].count("Carol"), 1)
        self.assertNotIn("other", line["said"])
        self.assertEqual(len(line["faces"]), 1)

    def test_a_name_from_another_server_is_drawn_as_text(self):
        a_report_alert([self.root], name="<b>Carol</b>")

        response = self.client.get(reverse("notifications"))

        self.assertContains(response, "&lt;b&gt;Carol&lt;/b&gt;")
        self.assertNotContains(response, "<b>Carol</b>")

    def test_a_line_says_who_on_the_staff_dealt_with_it(self):
        a_report_alert([self.root, self.mod])
        alert_handled("report:1", by=self.mod)

        self.assertEqual(self.lines()[0]["handled"], "Already handled by mod.")
        self.client.force_login(self.mod)
        self.assertEqual(self.lines()[0]["handled"], "Handled by you.")

    def test_a_pile_counts_how_much_of_it_was_dealt_with(self):
        a_report_alert([self.root], n=1)
        a_report_alert([self.root], n=2)

        alert_handled("report:1", by=self.mod)
        self.assertEqual(self.lines()[0]["handled"], "Already handled: 1 of 2.")

        alert_handled("report:2", by=self.mod)
        self.assertEqual(self.lines()[0]["handled"], "All already handled.")

    def test_a_problem_gone_of_itself_says_it_is_resolved(self):
        alert_staff(
            [self.root],
            kind=Notification.ALERT_HEALTH,
            key="health:deliveries:stalled:1",
            url="/moderation/health/",
            detail="deliveries:stalled",
        )
        alert_handled("health:deliveries:stalled:1")

        (line,) = self.lines()

        self.assertEqual(line["said"], "Health: deliveries have been queued for over two hours.")
        self.assertEqual(line["handled"], "Resolved.")
        self.assertFalse(line["show_faces"])

    def test_an_account_the_moderator_muted_is_still_named_to_them(self):
        FediMute.objects.create(actor=self.root.fediactor, remote_actor_id=CAROL)
        alert_staff(
            [self.root],
            kind=Notification.ALERT_REPORT,
            key="report:1",
            url="/moderation/reports/1/",
            who={"name": "Carol", "handle": "@carol@peer.example"},
        )

        self.assertEqual(len(self.lines()), 1)

    def test_alerts_are_filed_under_the_server_tab(self):
        a_report_alert([self.root])

        self.assertEqual(len(self.lines(kind="moderators")), 1)
        self.assertEqual(self.lines(kind="likes"), [])


@override_settings(**CONFIGURED)
class AlertSwitchTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        cls.mod = staff("mod", a_role("Reports", 10, Capability.MANAGE_REPORTS))
        cls.bob = a_member("bob")

    def panel(self, user):
        self.client.force_login(user)
        return self.client.get(reverse("settings"), {"tab": "notifications"})

    def test_a_moderator_is_offered_the_switches_of_their_role_alone(self):
        response = self.panel(self.mod)

        self.assertContains(response, "Staff alerts")
        self.assertContains(response, "A report comes in")
        self.assertContains(response, "A mention is held as possible spam")
        self.assertNotContains(response, "A sign-up waits for approval")

    def test_a_member_outside_the_staff_is_offered_none(self):
        response = self.panel(self.bob)

        self.assertNotContains(response, "Staff alerts")
        self.assertNotContains(response, "alert_on_")

    def test_saving_leaves_alone_the_switches_a_role_was_not_shown(self):
        self.client.force_login(self.mod)

        self.client.post(
            reverse("settings"),
            {"tab": "notifications", "alerts_shown": ["alert_on_report", "alert_on_held"]},
        )

        profile = self.mod.userprofile
        profile.refresh_from_db()
        self.assertFalse(profile.alert_on_report)
        self.assertFalse(profile.alert_on_held)
        self.assertTrue(profile.alert_on_sign_up)
        self.assertTrue(profile.alert_on_health)

    def test_one_switch_decides_both_the_list_and_the_push(self):
        a_report_alert([self.mod])
        row = Notification.objects.get()
        self.assertTrue(wanted(row))

        profile = self.mod.userprofile
        profile.alert_on_report = False
        profile.save()
        row.refresh_from_db()

        self.assertFalse(wanted(row))
        self.assertEqual(a_report_alert([self.mod], n=2), 0)


@override_settings(**CONFIGURED)
class AlertPushTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        cls.mod = staff("mod", a_role("Reports", 10, Capability.MANAGE_REPORTS))
        cls.root = a_superuser()
        a_report_alert([cls.mod])
        cls.row = Notification.objects.get()
        cls.device = PushDevice.objects.create(
            user=cls.mod, endpoint="https://push.example/send/1", p256dh="pub", auth="secret"
        )

    def send(self):
        with patch(
            "connectors.webpush.deliver", return_value=Sent(ok=True, status=201, gone=False)
        ) as sent:
            taken = deliver_push(self.row.pk, self.device.pk)
        return taken, sent

    def test_the_push_says_what_the_line_says_and_opens_the_report(self):
        body = json.loads(payload_for(self.row))

        self.assertEqual(body["title"], "New report: Carol.")
        self.assertEqual(body["body"], "")
        self.assertEqual(where_it_leads(self.row), "https://example.com/moderation/reports/1/")

    def test_a_name_handed_to_a_push_is_never_marked_safe(self):
        said = sentence(Notification.ALERT_REPORT, "<b>Carol</b>", 1)

        self.assertNotIsInstance(said, SafeData)
        self.assertEqual(said, "New report: <b>Carol</b>.")

    def test_an_alert_dealt_with_before_the_push_leaves_is_not_pushed(self):
        alert_handled("report:1", by=self.root)
        self.row.refresh_from_db()

        taken, sent = self.send()

        self.assertFalse(taken)
        sent.assert_not_called()

    def test_an_alert_still_waiting_is_pushed(self):
        taken, sent = self.send()

        self.assertTrue(taken)
        sent.assert_called_once()


@override_settings(**CONFIGURED)
class AlertSoundTests(TestCase):
    def test_an_alert_another_moderator_dealt_with_rings_nothing(self):
        root = a_superuser()
        a_report_alert([root])
        self.assertTrue(newest_worth_a_sound(root))

        alert_handled("report:1")

        self.assertEqual(newest_worth_a_sound(root), 0)


class ForgettingAlertsTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        cls.root = a_superuser()

    def test_an_alert_dealt_with_a_week_ago_goes_and_one_still_waiting_stays(self):
        for n in range(3):
            a_report_alert([self.root], n=n)
        now = timezone.now()
        Notification.objects.filter(ap_id__endswith=":0").update(handled_at=now - timedelta(days=8))
        Notification.objects.filter(ap_id__endswith=":1").update(handled_at=now - timedelta(days=6))
        Notification.objects.filter(ap_id__endswith=":2").update(
            created_at=now - timedelta(days=60)
        )

        for n in (1, 2):
            alert_staff([self.root], kind=Notification.ALERT_JOINED, key=f"joined:{n}", url="/x/")
        Notification.objects.filter(ap_id__endswith="joined:1").update(
            created_at=now - timedelta(days=8)
        )

        self.assertEqual(forget_handled_alerts(now=now), 2)

        self.assertEqual(
            sorted(Notification.objects.values_list("ap_id", flat=True)),
            [
                "moviebuff:alert:joined:2",
                "moviebuff:alert:report:1",
                "moviebuff:alert:report:2",
            ],
        )
