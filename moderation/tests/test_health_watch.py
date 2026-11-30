"""The health watch: told when a problem appears, once, and again only if it comes back."""

from datetime import timedelta
from unittest.mock import patch

from django.core.cache import cache
from django.db import connection
from django.test import TestCase, override_settings
from django.utils import timezone

from fedi.models import FediActivity, FediDelivery, FediFollower
from moderation.models import Capability, HealthProblem
from moderation.selectors_health import Reading, deliveries
from moderation.services.health_watch import problems_in, watch_health
from notifications.alerts import problem_named
from notifications.models import Notification
from notifications.tests.harness import a_member as a_federated_member

from .harness import a_role, a_superuser, staff

FINE = {
    "queues": Reading({"reason": "", "queues": []}),
    "beat_tasks": Reading([]),
    "deliveries": Reading({"failed": {"n": 3, "more": False}, "stalled": False, "failing": False}),
    "inbox": Reading({"backlog": {"n": 0, "more": False}, "held": {"n": 0, "more": False}}),
    "farewells": Reading({"pending": {"n": 0, "more": False}, "stranded": {"n": 0, "more": False}}),
    "pending_migrations": Reading([]),
    "configuration": Reading([{"key": "email", "state": "ok"}]),
    "system_checks": Reading([]),
    "disks": Reading([{"key": "cache_dir", "low": False}]),
}


def with_(**changes):
    return {**FINE, **changes}


STUCK = with_(
    deliveries=Reading({"failed": {"n": 3, "more": False}, "stalled": True, "failing": False})
)


@override_settings(
    ACTIVITYPUB_ENABLED=True,
    ACTIVITYPUB_DOMAIN="https://example.com",
    ROOT_URLCONF="moviebuff.urls",
)
class HealthWatchTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        cls.ops = staff("ops", a_role("Ops", 10, Capability.VIEW_DEVOPS))
        cls.reports = staff("reports", a_role("Reports", 11, Capability.MANAGE_REPORTS))
        cls.root = a_superuser()

    def watch(self, report):
        with patch("moderation.services.health_watch.health_report", return_value=report):
            return watch_health()

    def alerts(self):
        return Notification.objects.filter(kind=Notification.ALERT_HEALTH)

    def test_a_server_in_good_health_tells_nobody(self):
        self.assertEqual(self.watch(FINE), {"new": [], "gone": []})
        self.assertFalse(self.alerts().exists())

    def test_a_problem_is_told_to_whoever_sees_the_health_page_and_nobody_else(self):
        self.watch(STUCK)

        self.assertEqual(
            set(self.alerts().values_list("recipient__username", flat=True)), {"ops", "root"}
        )
        self.assertEqual(self.alerts().first().subject_text, "deliveries:stalled")

    def test_a_problem_that_lasts_is_told_once(self):
        self.watch(STUCK)
        self.watch(STUCK)

        self.assertEqual(self.alerts().filter(recipient=self.ops).count(), 1)

    def test_a_problem_gone_says_so_and_coming_back_is_told_afresh(self):
        self.watch(STUCK)

        self.assertEqual(self.watch(FINE), {"new": [], "gone": ["deliveries:stalled"]})
        told = self.alerts().get(recipient=self.ops)
        self.assertIsNotNone(told.handled_at)
        self.assertIsNone(told.handled_by)
        self.assertFalse(HealthProblem.objects.exists())

        self.watch(STUCK)

        self.assertEqual(self.alerts().filter(recipient=self.ops).count(), 2)
        self.assertEqual(
            self.alerts().filter(recipient=self.ops, handled_at__isnull=True).count(), 1
        )

    def test_a_reading_that_fails_does_not_pass_for_its_problems_mended(self):
        self.watch(STUCK)

        result = self.watch(with_(deliveries=Reading(readable=False)))

        self.assertEqual(result, {"new": ["unreadable:deliveries"], "gone": []})
        self.assertFalse(self.alerts().filter(handled_at__isnull=False).exists())

    def test_a_probe_missing_from_the_report_does_not_pass_for_mended(self):
        self.watch(STUCK)

        report = dict(FINE)
        del report["deliveries"]

        self.assertEqual(self.watch(report)["gone"], [])

    def test_a_probe_whose_query_fails_leaves_the_others_to_be_told(self):
        from moderation import selectors_health

        def broken():
            with connection.cursor() as cursor:
                cursor.execute("SELECT * FROM no_such_table_here")

        broken.__name__ = "inbox"
        probes = tuple(
            broken if probe.__name__ == "inbox" else probe for probe in selectors_health.PROBES
        )
        cache.clear()
        with patch.object(selectors_health, "PROBES", probes):
            result = watch_health()

        self.assertIn("unreadable:inbox", result["new"])
        self.assertTrue(self.alerts().filter(recipient=self.ops).exists())

    def test_the_first_watch_tells_whatever_is_already_wrong(self):
        self.watch(with_(configuration=Reading([{"key": "email", "state": "warn"}])))

        self.assertEqual(
            list(HealthProblem.objects.values_list("key", flat=True)), ["configuration:email"]
        )
        self.assertTrue(self.alerts().filter(recipient=self.ops).exists())

    def test_a_switched_off_health_alert_is_not_written(self):
        profile = self.ops.userprofile
        profile.alert_on_health = False
        profile.save()

        self.watch(STUCK)

        self.assertEqual(set(self.alerts().values_list("recipient__username", flat=True)), {"root"})


class ProblemsReadTests(TestCase):
    def test_each_reading_names_what_it_marks_as_wrong(self):
        report = {
            "queues": Reading({"reason": "unreachable", "queues": []}),
            "beat_tasks": Reading(
                [
                    {"name": "a", "last_at": timezone.now(), "last_ok": False, "overdue": False},
                    {"name": "b", "last_at": timezone.now(), "last_ok": True, "overdue": True},
                    {"name": "c", "last_at": None, "last_ok": None, "overdue": False},
                    {"name": "d", "last_at": timezone.now(), "last_ok": True, "overdue": False},
                ]
            ),
            "deliveries": Reading(
                {
                    "failed": {"n": 0, "more": False},
                    "stalled": False,
                    "failing": True,
                }
            ),
            "inbox": Reading({"backlog": {"n": 1, "more": False}, "held": {"n": 9, "more": False}}),
            "farewells": Reading(
                {"pending": {"n": 4, "more": False}, "stranded": {"n": 1, "more": False}}
            ),
            "pending_migrations": Reading(["users.0099_x"]),
            "configuration": Reading(
                [{"key": "email", "state": "warn"}, {"key": "cache_dir", "state": "na"}]
            ),
            "system_checks": Reading([{"id": "notifications.W001", "message": "", "error": False}]),
            "disks": Reading([{"key": "export_dir", "low": True}]),
        }

        found, unread = problems_in(report)

        self.assertEqual(
            found,
            {
                "queues:unreachable",
                "beat:failed:a",
                "beat:overdue:b",
                "deliveries:failing",
                "inbox:backlog",
                "farewells:stranded",
                "migrations:pending",
                "configuration:email",
                "check:notifications.W001",
                "disk:export_dir",
            },
        )
        self.assertEqual(unread, ())

    def test_every_problem_reads_as_words(self):
        for key, said in (
            ("check:notifications.W001", "push services refuse the contact address"),
            ("check:security.W004", "a deployment check warns: security.W004"),
            ("beat:overdue:warm-calendar", "a task on a clock is overdue: warm-calendar"),
            ("disk:export_dir", "disk space is low"),
            ("unreadable:queues", "a reading could not be taken: queues"),
            ("something:new", "something needs looking at"),
        ):
            with self.subTest(key=key):
                self.assertEqual(problem_named(key), said)


@override_settings(ACTIVITYPUB_ENABLED=True, ACTIVITYPUB_DOMAIN="https://example.com")
class FailingDeliveriesTests(TestCase):
    """Most of the last hour's deliveries failing, and enough of them for it to mean ours."""

    @classmethod
    def setUpTestData(cls):
        alice = a_federated_member("alice")
        cls.follower = FediFollower.objects.create(
            actor=alice.fediactor,
            remote_actor_id="https://peer.example/users/bob",
            inbox="https://peer.example/inbox",
        )

    def setUp(self):
        cache.clear()

    def ended(self, sent, failed):
        statuses = [FediDelivery.SENT] * sent + [FediDelivery.FAILED] * failed
        for n, status in enumerate(statuses):
            activity = FediActivity.objects.create(
                actor=self.follower.actor,
                ap_id=f"https://example.com/a/{sent}-{failed}-{n}",
                type="Create",
                payload={},
            )
            FediDelivery.objects.create(activity=activity, follower=self.follower, status=status)

    def test_a_delivery_still_queued_past_every_retry_has_stalled(self):
        self.ended(0, 0)
        activity = FediActivity.objects.create(
            actor=self.follower.actor, ap_id="https://example.com/a/q", type="Create", payload={}
        )
        queued = FediDelivery.objects.create(activity=activity, follower=self.follower)
        self.assertFalse(deliveries()["stalled"])

        # Sent out again (an edit) a day after it was made: what counts is the last time.
        FediDelivery.objects.filter(pk=queued.pk).update(
            created_at=timezone.now() - timedelta(days=1)
        )
        self.assertFalse(deliveries()["stalled"])

        for hours, stalled in ((1.5, False), (2.5, True)):
            with self.subTest(hours=hours):
                FediDelivery.objects.filter(pk=queued.pk).update(
                    updated_at=timezone.now() - timedelta(hours=hours)
                )
                self.assertIs(deliveries()["stalled"], stalled)

    def test_deliveries_sent_out_long_ago_do_not_count(self):
        self.ended(0, 10)
        FediDelivery.objects.update(updated_at=timezone.now() - timedelta(hours=4))

        self.assertFalse(deliveries()["failing"])

    def test_the_share_of_failures_decides(self):
        for sent, failed, failing in ((4, 6, True), (5, 5, False), (0, 9, False), (0, 10, True)):
            with self.subTest(sent=sent, failed=failed):
                FediDelivery.objects.all().delete()
                self.ended(sent, failed)

                self.assertIs(deliveries()["failing"], failing)
