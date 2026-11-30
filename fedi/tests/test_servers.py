"""Other servers as this one knows them: their record, their failures, and when deliveries stop."""

import socket
from datetime import date, timedelta
from unittest.mock import MagicMock, patch

import requests
from django.core.cache import cache
from django.test import TestCase, override_settings
from django.utils import timezone

from fedi.models import (
    FediDomainBlock,
    FediFollowing,
    FediLike,
    FediRemoteActor,
    FediRemoteState,
    FediReport,
    FediServer,
)
from fedi.services.domains import SUSPEND, block_domain, purge_domain
from fedi.services.servers import (
    FAILING_DAYS_TO_PAUSE,
    delivery_answered,
    delivery_paused,
    fetched_from,
    heard_from,
    noticed,
    restart_delivery,
    software_read,
    stop_delivery,
)
from fedi.tasks import send_follow
from fedi.tests.fakes import resolving_publicly
from fedi.utils import nodeinfo_of_host, post_activity
from notifications.tests.harness import a_member, a_peer, a_post, deliver

PEER = "https://peer.example/users/carol"
INBOX = "https://peer.example/inbox"


def on(day: int):
    """Pretend today is ``day`` days into November."""
    return patch("fedi.services.servers.timezone.localdate", return_value=date(2026, 11, day))


@override_settings(ACTIVITYPUB_ENABLED=True, ACTIVITYPUB_DOMAIN="https://example.com")
class ServerRecordTests(TestCase):
    def setUp(self):
        cache.clear()

    def fail_on(self, days):
        for day in days:
            with on(day), self.captureOnCommitCallbacks(execute=True):
                delivery_answered(INBOX, None)

    def test_a_server_is_recorded_the_first_time_an_account_of_it_is_held(self):
        FediRemoteActor.objects.create(id=PEER, username="carol", host="peer.example")

        self.assertTrue(FediServer.objects.filter(host="peer.example").exists())

    def test_hearing_from_a_server_dates_it(self):
        heard_from(f"{PEER}#main-key")

        self.assertIsNotNone(FediServer.objects.get(host="peer.example").last_seen_at)

    def test_deliveries_stop_after_failures_on_seven_distinct_days(self):
        self.fail_on([1, 1, 2, 3, 4, 5, 6])
        self.assertFalse(delivery_paused(INBOX))

        self.fail_on([7])

        server = FediServer.objects.get(host="peer.example")
        self.assertEqual(len(server.failure_days), FAILING_DAYS_TO_PAUSE)
        self.assertTrue(delivery_paused(INBOX))
        self.assertFalse(server.paused_by_hand)

    def test_one_delivery_that_goes_through_forgets_the_failures_and_starts_them_again(self):
        self.fail_on(range(1, 8))

        delivery_answered(INBOX, 202)

        server = FediServer.objects.get(host="peer.example")
        self.assertEqual((server.failure_days, server.delivery_paused_at), ([], None))
        self.assertFalse(delivery_paused(INBOX))

    def test_a_refusal_says_the_server_is_there_but_no_answer_does_not(self):
        delivery_answered(INBOX, 403)
        delivery_answered(INBOX, 410)
        delivery_answered(INBOX, 501)
        self.assertEqual(FediServer.objects.filter(host="peer.example").count(), 0)

        for status in (500, 401, 429, None):
            with self.subTest(status=status):
                FediServer.objects.all().delete()
                cache.clear()
                delivery_answered(INBOX, status)
                self.assertEqual(len(FediServer.objects.get().failure_days), 1)

    def test_something_that_checks_out_from_it_lifts_a_pause_its_failures_earned(self):
        self.fail_on(range(1, 8))

        heard_from(f"{PEER}#main-key")

        self.assertFalse(delivery_paused(INBOX))

    def test_a_pause_a_moderator_made_only_a_moderator_lifts(self):
        with self.captureOnCommitCallbacks(execute=True):
            stop_delivery("peer.example")

        delivery_answered(INBOX, 202)
        heard_from(f"{PEER}#main-key")

        self.assertTrue(delivery_paused(INBOX))
        with self.captureOnCommitCallbacks(execute=True):
            self.assertTrue(restart_delivery("peer.example"))
        self.assertFalse(delivery_paused(INBOX))

    def test_a_paused_server_is_not_dialled_and_its_refusal_is_not_counted(self):
        with self.captureOnCommitCallbacks(execute=True):
            stop_delivery("peer.example")
        actor = a_member("alice").fediactor

        with patch("fedi.utils._dialled_post") as dialled:
            self.assertIsNone(post_activity(actor, INBOX, {"type": "Like"}))

        dialled.assert_not_called()

    def test_an_address_refused_before_dialling_is_no_failure_of_its_server(self):
        actor = a_member("alice").fediactor

        with (
            resolving_publicly(),
            patch(
                "fedi.utils._dialled_post", side_effect=requests.exceptions.InvalidURL("refused")
            ),
        ):
            post_activity(actor, INBOX, {"type": "Like"})

        self.assertFalse(FediServer.objects.filter(host="peer.example").exclude(failure_days=[]))

    def test_a_delivery_answered_counts_from_the_door_every_post_goes_through(self):
        actor = a_member("alice").fediactor
        answered = MagicMock(status_code=503, text="")

        with patch("fedi.utils._dialled_post", return_value=answered):
            post_activity(actor, INBOX, {"type": "Like"})

        self.assertEqual(len(FediServer.objects.get(host="peer.example").failure_days), 1)

    def test_a_server_whose_name_no_longer_resolves_is_counted_and_paused(self):
        actor = a_member("alice").fediactor

        with patch("fedi.utils.socket.getaddrinfo", side_effect=socket.gaierror("gone")):
            for day in range(1, 8):
                with on(day), self.captureOnCommitCallbacks(execute=True):
                    post_activity(actor, INBOX, {"type": "Like"})

        self.assertTrue(delivery_paused(INBOX))

    def test_a_pause_is_lifted_and_failures_forgotten_though_the_cache_lost_them(self):
        self.fail_on(range(1, 8))
        cache.clear()

        heard_from(f"{PEER}#main-key")

        server = FediServer.objects.get(host="peer.example")
        self.assertEqual((server.failure_days, server.delivery_paused_at), ([], None))

    def test_one_failure_is_forgotten_by_the_next_success_whatever_the_cache_holds(self):
        self.fail_on([1])
        cache.clear()

        delivery_answered(INBOX, 202)

        self.assertEqual(FediServer.objects.get(host="peer.example").failure_days, [])

    def test_this_server_is_never_one_of_the_others(self):
        noticed("example.com")
        heard_from("https://example.com/users/alice#main-key")

        self.assertFalse(FediServer.objects.filter(host="example.com").exists())

    def test_something_signed_arriving_at_the_inbox_dates_its_server(self):
        member = a_member("ruth")
        peer = a_peer(PEER, username="carol", name="Carol")

        deliver(
            {
                "id": f"{PEER}/likes/1",
                "type": "Like",
                "actor": PEER,
                "object": f"{member.fediactor.actor_id}/nothing",
            },
            to="ruth",
            signed_by=peer,
        )

        self.assertIsNotNone(FediServer.objects.get(host="peer.example").last_seen_at)

    def test_reading_a_server_s_nodeinfo_keeps_what_it_runs(self):
        well_known = {
            "links": [
                {
                    "rel": "http://nodeinfo.diaspora.software/ns/schema/2.0",
                    "href": "https://peer.example/nodeinfo/2.0",
                }
            ]
        }
        document = {"software": {"name": "akkoma", "version": "3.13"}}

        with patch("fedi.utils._dialled_document", side_effect=[well_known, document]):
            nodeinfo_of_host("peer.example")

        server = FediServer.objects.get(host="peer.example")
        self.assertEqual((server.software, server.version), ("akkoma", "3.13"))

    def test_a_server_that_answers_a_fetch_has_the_pause_its_failures_earned_lifted(self):
        self.fail_on(range(1, 8))

        fetched_from(f"{PEER}")

        self.assertFalse(delivery_paused(INBOX))

    def test_an_inbox_on_another_port_is_not_charged_to_the_server_named(self):
        for day in range(1, 8):
            with on(day), self.captureOnCommitCallbacks(execute=True):
                delivery_answered("https://peer.example:1/inbox", None)

        self.assertFalse(FediServer.objects.filter(host="peer.example").exclude(failure_days=[]))

    def test_a_follow_to_a_server_a_moderator_stopped_says_so_and_stops(self):
        member = a_member("ruth")
        following = FediFollowing.objects.create(
            actor=member.fediactor,
            remote_actor_id=PEER,
            state=FediFollowing.PENDING,
            follow_ap_id=f"{member.fediactor.actor_id}/follows/1",
        )
        with self.captureOnCommitCallbacks(execute=True):
            stop_delivery("peer.example")

        with (
            patch("fedi.tasks.fetch_actor", return_value={"id": PEER, "inbox": INBOX}),
            patch("fedi.utils._dialled_post") as dialled,
        ):
            send_follow.apply(args=[following.pk])

        dialled.assert_not_called()
        following.refresh_from_db()
        self.assertEqual(following.last_error, "gave_up:delivery_stopped")

    def test_what_a_server_runs_is_kept_from_its_nodeinfo(self):
        software_read("peer.example", {"software": {"name": "mastodon", "version": "4.4.1"}})

        server = FediServer.objects.get(host="peer.example")
        self.assertEqual((server.software, server.version), ("mastodon", "4.4.1"))
        self.assertIsNotNone(server.software_read_at)


@override_settings(ACTIVITYPUB_ENABLED=True, ACTIVITYPUB_DOMAIN="https://example.com")
class PurgeTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        cls.alice = a_member("alice")
        FediRemoteActor.objects.create(id=PEER, username="carol", host="peer.example")
        FediRemoteActor.objects.create(
            id="https://fine.example/users/dan", username="dan", host="fine.example"
        )

    def test_a_purge_forgets_the_accounts_of_a_suspended_domain_and_keeps_the_reports(self):
        report = FediReport.objects.create(
            account=PEER, ap_id="https://example.com/actor/flags/1", comment="Rude"
        )
        with self.captureOnCommitCallbacks(execute=True):
            block_domain(domain="peer.example", severity=SUSPEND)

        purged = purge_domain("peer.example")

        self.assertEqual(purged["accounts"], 1)
        self.assertFalse(FediRemoteActor.objects.filter(id=PEER).exists())
        self.assertTrue(FediRemoteActor.objects.filter(host="fine.example").exists())
        report.refresh_from_db()
        self.assertEqual(report.comment, "Rude")
        self.assertIsNotNone(FediServer.objects.get(host="peer.example").purged_at)

    def test_a_server_a_narrower_block_only_limits_is_not_purged_with_its_domain(self):
        FediRemoteActor.objects.create(
            id="https://ok.peer.example/users/eve", username="eve", host="ok.peer.example"
        )
        with self.captureOnCommitCallbacks(execute=True):
            block_domain(domain="peer.example", severity=SUSPEND)
            block_domain(domain="ok.peer.example", severity=FediDomainBlock.Severity.LIMIT)

        purge_domain("peer.example")

        self.assertFalse(FediRemoteActor.objects.filter(id=PEER).exists())
        self.assertTrue(FediRemoteActor.objects.filter(host="ok.peer.example").exists())

    def test_a_purge_forgets_what_accounts_it_kept_no_row_for_left_too(self):
        stranger = "https://peer.example/users/nobody"
        FediLike.objects.create(
            actor_id=stranger,
            parent_note_id="https://example.com/notes/1",
            ap_id="https://peer.example/likes/1",
        )
        FediRemoteState.objects.create(
            ap_id="https://peer.example./notes/1", kind="note", host="peer.example."
        )
        with self.captureOnCommitCallbacks(execute=True):
            block_domain(domain="peer.example", severity=SUSPEND)

        purge_domain("peer.example")

        self.assertFalse(FediLike.objects.filter(actor_id=stranger).exists())
        self.assertFalse(FediRemoteState.objects.exists())

    def test_a_domain_no_longer_suspended_is_not_purged(self):
        block_domain(domain="peer.example", severity=FediDomainBlock.Severity.LIMIT)

        self.assertEqual(purge_domain("peer.example"), {})
        self.assertTrue(FediRemoteActor.objects.filter(id=PEER).exists())

    def test_our_own_server_is_never_recorded_as_another(self):
        a_post(self.alice)

        self.assertFalse(FediServer.objects.filter(host="example.com").exists())

    def test_a_server_first_seen_is_dated_when_it_was(self):
        server = FediServer.objects.get(host="peer.example")

        self.assertLess(timezone.now() - server.first_seen_at, timedelta(minutes=1))
