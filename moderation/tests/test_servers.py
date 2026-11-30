"""Other servers, for whoever moderates them: the list, a server's page, its block and its purge."""

from datetime import timedelta
from unittest.mock import patch

from django.core.cache import cache
from django.db import connection
from django.test import TestCase, override_settings
from django.test.utils import CaptureQueriesContext
from django.urls import reverse
from django.utils import timezone

from fedi.models import FediDomainBlock, FediFollowing, FediRemoteActor, FediReport, FediServer
from moderation.models import Capability, ModerationAction, ServerNote
from notifications.tests.harness import a_member

from .harness import a_role, staff

CAROL = "https://bad.example/users/carol"


@override_settings(
    ACTIVITYPUB_ENABLED=True,
    ACTIVITYPUB_DOMAIN="https://example.com",
    ROOT_URLCONF="moviebuff.urls",
)
class ServersTestCase(TestCase):
    def setUp(self):
        cache.clear()
        self.mod = staff("mod", a_role("Federation", 10, Capability.MANAGE_FEDERATION))
        FediRemoteActor.objects.create(id=CAROL, username="carol", host="bad.example")
        FediRemoteActor.objects.create(
            id="https://fine.example/users/dan", username="dan", host="fine.example"
        )
        self.client.force_login(self.mod)

    def block(self, **fields):
        data = {"domain": "bad.example", "severity": "suspend", **fields}
        with self.captureOnCommitCallbacks(execute=True):
            return self.client.post(reverse("moderation_server_new_block"), data)


class ListTests(ServersTestCase):
    def test_the_servers_known_are_listed_most_accounts_first_with_their_block(self):
        FediRemoteActor.objects.create(
            id="https://bad.example/users/eve", username="eve", host="bad.example"
        )
        self.block(severity="limit")

        page = self.client.get(reverse("moderation_servers"))

        rows = list(page.context["rows"])
        self.assertEqual([row.host for row in rows], ["bad.example", "fine.example"])
        self.assertEqual(rows[0].accounts, 2)
        self.assertContains(page, "Limited")

    def test_the_list_narrows_to_the_blocked_and_to_a_name(self):
        self.block()

        blocked = self.client.get(reverse("moderation_servers"), {"state": "blocked"})
        named = self.client.get(reverse("moderation_servers"), {"q": "fine"})

        self.assertEqual([row.host for row in blocked.context["rows"]], ["bad.example"])
        self.assertEqual([row.host for row in named.context["rows"]], ["fine.example"])

    def test_the_blocks_are_listed_on_their_own(self):
        self.block(public_comment="Spam")

        page = self.client.get(reverse("moderation_servers"), {"view": "blocks"})

        self.assertContains(page, "bad.example")
        self.assertContains(page, "Spam")


class SortTests(ServersTestCase):
    def setUp(self):
        super().setUp()
        FediRemoteActor.objects.create(
            id="https://bad.example/users/eve", username="eve", host="bad.example"
        )
        FediServer.objects.get_or_create(host="quiet.example")
        now = timezone.now()
        known = {
            "bad.example": (3, 2, "mastodon"),
            "fine.example": (1, None, "neodb"),
            "quiet.example": (2, 1, "mastodon"),
        }
        for host, (first, last, software) in known.items():
            FediServer.objects.filter(host=host).update(
                first_seen_at=now - timedelta(days=first),
                last_seen_at=None if last is None else now - timedelta(days=last),
                software=software,
            )

    def hosts(self, **asked):
        page = self.client.get(reverse("moderation_servers"), asked)
        return [row.host for row in page.context["rows"]]

    def test_servers_come_most_accounts_first_and_sort_by_name_first_seen_or_contact(self):
        self.assertEqual(self.hosts(), ["bad.example", "fine.example", "quiet.example"])
        self.assertEqual(self.hosts(sort="name"), ["bad.example", "fine.example", "quiet.example"])
        self.assertEqual(self.hosts(sort="seen"), ["fine.example", "quiet.example", "bad.example"])
        self.assertEqual(
            self.hosts(sort="contact"), ["quiet.example", "bad.example", "fine.example"]
        )

    def test_the_list_narrows_to_a_software_offered_from_those_known(self):
        page = self.client.get(reverse("moderation_servers"))

        self.assertEqual(page.context["softwares"], ["mastodon", "neodb"])
        self.assertEqual(self.hosts(software="neodb"), ["fine.example"])
        self.assertEqual(
            self.hosts(software="mastodon", sort="name"), ["bad.example", "quiet.example"]
        )

    def test_an_unknown_sort_or_software_reads_as_the_default(self):
        everything = ["bad.example", "fine.example", "quiet.example"]

        self.assertEqual(self.hosts(sort="nonsense"), everything)
        self.assertEqual(self.hosts(software="pleroma"), everything)

    def test_the_next_page_keeps_the_sort_and_the_software(self):
        FediServer.objects.bulk_create(
            FediServer(host=f"s{n:02d}.example", software="akkoma") for n in range(51)
        )
        asked = {"sort": "name", "software": "akkoma"}

        page = self.client.get(reverse("moderation_servers"), asked)
        rest = self.client.get(page.context["next_page_url"])

        self.assertIn("software=akkoma", page.context["next_page_url"])
        self.assertEqual([row.host for row in rest.context["rows"]], ["s50.example"])

    def test_reading_the_list_costs_the_same_however_long_it_is(self):
        url = reverse("moderation_servers")
        self.client.get(url, {"sort": "contact"})
        with CaptureQueriesContext(connection) as few:
            self.client.get(url, {"sort": "contact"})
        FediServer.objects.bulk_create(
            FediServer(host=f"more{n}.example", software=f"soft{n}") for n in range(8)
        )
        with CaptureQueriesContext(connection) as many:
            self.client.get(url, {"sort": "contact"})

        self.assertEqual(len(many), len(few))


class BlockTests(ServersTestCase):
    def test_a_suspension_cuts_the_follows_and_is_logged(self):
        FediFollowing.objects.create(actor=a_member("ann").fediactor, remote_actor_id=CAROL)

        answer = self.block(reason="spam", public_comment="Spam wave")

        self.assertRedirects(answer, reverse("moderation_server", args=["bad.example"]))
        block = FediDomainBlock.objects.get()
        self.assertEqual((block.severity, block.public_comment), ("suspend", "Spam wave"))
        self.assertFalse(FediFollowing.objects.exists())
        line = ModerationAction.objects.get()
        self.assertEqual((line.kind, line.target_label), ("domain.blocked", "bad.example"))

    def test_changing_a_block_keeps_its_domain_and_logs_what_changed(self):
        self.block()

        self.client.post(
            reverse("moderation_server_block", args=["bad.example"]),
            {"domain": "other.example", "severity": "limit", "reject_reports": "on"},
        )

        block = FediDomainBlock.objects.get()
        self.assertEqual(
            (block.domain, block.severity, block.reject_reports), ("bad.example", "limit", True)
        )
        line = ModerationAction.objects.get(kind=ModerationAction.Kind.DOMAIN_CHANGED)
        self.assertEqual(line.data["severity"], ["suspend", "limit"])

    def test_a_block_that_does_nothing_is_refused_next_to_its_field(self):
        answer = self.block(severity="noop")

        self.assertEqual(answer.status_code, 400)
        self.assertIn("severity", answer.context["form"].errors)

    def test_unblocking_asks_first_then_logs(self):
        self.block()

        asked = self.client.get(reverse("moderation_server_unblock", args=["bad.example"]))
        with self.captureOnCommitCallbacks(execute=True):
            self.client.post(reverse("moderation_server_unblock", args=["bad.example"]))

        self.assertContains(asked, "stay cut")
        self.assertFalse(FediDomainBlock.objects.exists())
        self.assertTrue(ModerationAction.objects.filter(kind="domain.unblocked").exists())

    def test_only_a_suspended_server_is_offered_a_purge_and_it_runs_out_of_band(self):
        self.block(severity="limit")
        self.assertEqual(
            self.client.get(reverse("moderation_server_purge", args=["bad.example"])).status_code,
            404,
        )
        FediDomainBlock.objects.update(severity="suspend")
        cache.clear()

        with (
            patch("fedi.tasks.purge_suspended_domain.delay") as queued,
            self.captureOnCommitCallbacks(execute=True),
        ):
            self.client.post(reverse("moderation_server_purge", args=["bad.example"]))

        queued.assert_called_once_with("bad.example")
        self.assertTrue(ModerationAction.objects.filter(kind="domain.purged").exists())


class ServerPageTests(ServersTestCase):
    def test_the_page_says_what_is_held_of_a_server_and_how_it_fares(self):
        FediServer.objects.filter(host="bad.example").update(
            software="mastodon", version="4.4.1", failure_days=["2026-11-01"]
        )

        page = self.client.get(reverse("moderation_server", args=["bad.example"]))

        self.assertEqual(page.context["figures"]["accounts"], 1)
        self.assertContains(page, "mastodon 4.4.1")
        self.assertContains(page, "Deliveries failed on 1 day")
        self.assertContains(page, "Block this server")

    def test_deliveries_are_stopped_and_restarted_from_the_page_and_logged(self):
        url = reverse("moderation_server_delivery", args=["bad.example"])

        with self.captureOnCommitCallbacks(execute=True):
            self.client.post(url, {"action": "stop"})
        stopped = FediServer.objects.get(host="bad.example")
        with self.captureOnCommitCallbacks(execute=True):
            self.client.post(url, {"action": "restart"})

        self.assertTrue(stopped.paused_by_hand)
        self.assertIsNone(FediServer.objects.get(host="bad.example").delivery_paused_at)
        kinds = list(ModerationAction.objects.values_list("kind", flat=True))
        self.assertEqual(sorted(kinds), ["server.delivery_restarted", "server.delivery_stopped"])

    def test_a_note_is_kept_for_the_other_moderators(self):
        self.client.post(
            reverse("moderation_server_note", args=["bad.example"]), {"text": "Watch it."}
        )

        self.assertEqual(ServerNote.objects.get().text, "Watch it.")
        self.assertContains(
            self.client.get(reverse("moderation_server", args=["bad.example"])), "Watch it."
        )

    def test_a_name_no_server_has_is_not_a_page(self):
        for host in ("nowhere.example", "BAD.example", "not a host"):
            with self.subTest(host=host):
                self.assertEqual(
                    self.client.get(reverse("moderation_server", args=[host])).status_code, 404
                )

    def test_somebody_who_does_not_moderate_servers_is_refused(self):
        reader = staff("reader", a_role("Readers", 5, Capability.VIEW_AUDIT_LOG))
        self.client.force_login(reader)

        for url in (
            reverse("moderation_servers"),
            reverse("moderation_server", args=["bad.example"]),
            reverse("moderation_server_new_block"),
        ):
            with self.subTest(url=url):
                self.assertEqual(self.client.get(url).status_code, 403)
        self.assertEqual(
            self.client.post(
                reverse("moderation_server_delivery", args=["bad.example"]), {"action": "stop"}
            ).status_code,
            403,
        )


class ReviewFixTests(ServersTestCase):
    def test_a_block_that_only_refuses_reports_does_not_hide_the_suspension_above_it(self):
        self.block()
        FediRemoteActor.objects.create(
            id="https://sub.bad.example/users/x", username="x", host="sub.bad.example"
        )
        self.client.post(
            reverse("moderation_server_new_block"),
            {"domain": "sub.bad.example", "severity": "noop", "reject_reports": "on"},
        )

        page = self.client.get(reverse("moderation_server", args=["sub.bad.example"]))

        self.assertContains(page, "Suspended")
        self.assertContains(page, "Reports refused")
        self.assertContains(page, reverse("moderation_server_purge", args=["bad.example"]))

    def test_the_purge_says_how_many_accounts_its_subdomains_hold_too(self):
        FediRemoteActor.objects.create(
            id="https://sub.bad.example/users/x", username="x", host="sub.bad.example"
        )
        self.block()

        page = self.client.get(reverse("moderation_server_purge", args=["bad.example"]))

        self.assertEqual(page.context["figures"]["accounts"], 2)

    def test_a_server_the_log_still_names_keeps_a_page(self):
        self.client.post(
            reverse("moderation_server_new_block"),
            {"domain": "gone.example", "severity": "suspend"},
        )
        with self.captureOnCommitCallbacks(execute=True):
            self.client.post(reverse("moderation_server_unblock", args=["gone.example"]))

        page = self.client.get(reverse("moderation_server", args=["gone.example"]))

        self.assertEqual(page.status_code, 200)
        self.assertContains(page, "unblocked")

    def test_a_server_known_by_a_name_no_block_takes_still_has_a_page_and_controls(self):
        FediServer.objects.create(host="under_score.example")

        page = self.client.get(reverse("moderation_server", args=["under_score.example"]))
        with self.captureOnCommitCallbacks(execute=True):
            self.client.post(
                reverse("moderation_server_delivery", args=["under_score.example"]),
                {"action": "stop"},
            )

        self.assertEqual(page.status_code, 200)
        self.assertTrue(FediServer.objects.get(host="under_score.example").paused_by_hand)

    def test_nothing_is_done_to_a_server_this_one_never_met(self):
        answer = self.client.post(
            reverse("moderation_server_delivery", args=["never.example"]), {"action": "stop"}
        )
        noted = self.client.post(
            reverse("moderation_server_note", args=["never.example"]), {"text": "x"}
        )

        self.assertEqual((answer.status_code, noted.status_code), (404, 404))
        self.assertFalse(FediServer.objects.filter(host="never.example").exists())

    def test_blocking_a_server_twice_leads_to_its_block(self):
        self.block()

        answer = self.block(severity="limit")

        self.assertContains(answer, "already blocked", status_code=400)
        self.assertContains(
            answer, reverse("moderation_server_block", args=["bad.example"]), status_code=400
        )

    def test_hiding_a_name_is_spelled_out_in_the_log(self):
        self.block()
        self.client.post(
            reverse("moderation_server_block", args=["bad.example"]),
            {"severity": "suspend", "obfuscate": "on"},
        )
        reader = staff("reader", a_role("Readers", 5, Capability.VIEW_AUDIT_LOG))
        self.client.force_login(reader)

        page = self.client.get(reverse("moderation_log"))

        self.assertContains(page, "Name hidden on the About page")

    def test_report_counts_link_to_the_queue_only_for_whoever_may_open_it(self):
        FediReport.objects.create(account=CAROL, ap_id="https://example.com/actor/flags/1")
        FediReport.objects.create(
            account="https://bad.example/users/nobody", ap_id="https://example.com/actor/flags/2"
        )
        FediReport.objects.create(
            account="https://example.com/users/x",
            sent_by="https://bad.example/actor",
            ap_id="https://bad.example/flags/3",
        )
        url = reverse("moderation_server", args=["bad.example"])

        federation_only = self.client.get(url)
        both = staff(
            "both",
            a_role("Both", 9, Capability.MANAGE_FEDERATION, Capability.MANAGE_REPORTS),
        )
        self.client.force_login(both)
        with_reports = self.client.get(url)

        self.assertEqual(federation_only.context["figures"]["reports_about"], 2)
        self.assertEqual(federation_only.context["figures"]["reports_from"], 1)
        self.assertNotContains(federation_only, reverse("moderation_reports"))
        self.assertContains(with_reports, "?state=all&amp;server=bad.example")
        self.assertContains(with_reports, "?state=all&amp;from=bad.example")

    def test_a_server_s_history_includes_a_parent_block_that_only_refuses_reports(self):
        FediRemoteActor.objects.create(
            id="https://sub.bad.example/users/x", username="x", host="sub.bad.example"
        )
        self.client.post(
            reverse("moderation_server_new_block"),
            {"domain": "bad.example", "severity": "noop", "reject_reports": "on"},
        )

        page = self.client.get(reverse("moderation_server", args=["sub.bad.example"]))

        self.assertEqual([line.kind for line in page.context["history"]], ["domain.blocked"])

    def test_the_queue_says_when_it_shows_one_server_s_reports_only(self):
        handler = staff("handler", a_role("Handlers", 9, Capability.MANAGE_REPORTS))
        self.client.force_login(handler)

        page = self.client.get(reverse("moderation_reports"), {"from": "bad.example"})

        self.assertContains(page, "Only reports sent from bad.example")


class PublicTests(ServersTestCase):
    def test_the_about_page_lists_moderated_servers_with_their_comment(self):
        self.block(public_comment="Harassment", obfuscate="on")
        self.client.post(
            reverse("moderation_server_new_block"),
            {"domain": "quiet.example", "severity": "noop", "reject_reports": "on"},
        )
        self.client.logout()

        page = self.client.get(reverse("about"))

        self.assertContains(page, "bad.*****le")
        self.assertNotContains(page, "bad.example")
        self.assertContains(page, "Harassment")
        self.assertNotContains(page, "quiet.example")

    def test_a_limited_server_s_profile_opens_with_a_banner(self):
        self.block(severity="limit")
        self.client.logout()

        page = self.client.get(reverse("remote_profile", args=["bad.example", "carol"]))

        self.assertEqual(page.status_code, 200)
        self.assertContains(page, "moderators limit the server this comes from")
