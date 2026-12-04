"""The health tab: who may open it, and what it shows when parts of it cannot be read."""

import tempfile
from datetime import UTC, datetime, timedelta
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import redis
from celery.schedules import crontab
from celery.signals import task_failure, task_postrun
from django.core.cache import cache
from django.core.checks import Error, Warning
from django.db import connection
from django.test import TestCase, override_settings
from django.test.utils import CaptureQueriesContext
from django.urls import reverse
from django.utils import timezone

from fedi.models import FediActivity, FediDelivery, FediFollower, FediInboxActivity, FediServer
from fedi.tasks import refresh_remote_states, sweep_farewells
from moderation import selectors_health
from moderation.models import Capability
from moviebuff.task_runs import KEY

from .harness import a_member, a_role, a_superuser, staff

SWEEP = "fedi.tasks.sweep_farewells"


def the_page(client):
    return client.get(reverse("moderation_health"))


class HealthTestCase(TestCase):
    def setUp(self):
        cache.clear()
        self.addCleanup(cache.clear)


class WhoMayReadHealthTests(HealthTestCase):
    def test_a_guest_and_a_member_without_a_role_are_told_nothing_is_there(self):
        self.assertEqual(the_page(self.client).status_code, 404)
        self.client.force_login(a_member("alice"))
        self.assertEqual(the_page(self.client).status_code, 404)

    def test_staff_without_the_capability_are_refused(self):
        self.client.force_login(staff("mod", a_role("Mods", 5, Capability.VIEW_DASHBOARD)))
        self.assertEqual(the_page(self.client).status_code, 403)

    def test_the_capability_opens_it_and_the_tab_is_offered(self):
        self.client.force_login(staff("ops", a_role("Ops", 5, Capability.VIEW_DEVOPS)))
        page = the_page(self.client)
        self.assertEqual(page.status_code, 200)
        self.assertContains(page, reverse("moderation_health"))

    def test_the_tab_is_not_offered_to_staff_who_may_not_open_it(self):
        self.client.force_login(staff("mod", a_role("Mods", 5, Capability.VIEW_DASHBOARD)))
        self.assertNotContains(
            self.client.get(reverse("moderation_home")), reverse("moderation_health")
        )


class QueueTests(HealthTestCase):
    def setUp(self):
        super().setUp()
        self.client.force_login(a_superuser())

    @override_settings(CELERY_BROKER_URL="redis://broker.example:6379/0")
    def test_a_broker_that_does_not_answer_leaves_the_rest_of_the_page(self):
        with patch.object(
            selectors_health, "_broker_client", side_effect=redis.ConnectionError("down")
        ):
            page = the_page(self.client)

        self.assertEqual(page.status_code, 200)
        self.assertContains(page, "The broker did not answer.")
        self.assertContains(page, "unknown")
        self.assertContains(page, "PostgreSQL")
        self.assertContains(page, "Tasks on a clock")

    @override_settings(
        CELERY_BROKER_URL="redis://broker.example:6379/0", CELERY_PEER_READS_QUEUE="peer-reads"
    )
    def test_each_queue_is_counted_from_the_broker(self):
        client = MagicMock()
        client.llen.side_effect = {"celery": 3, "peer-reads": 12}.__getitem__
        with patch.object(selectors_health, "_broker_client", return_value=client):
            report = selectors_health.queues()

        self.assertEqual(
            report["queues"],
            [{"name": "celery", "length": 3}, {"name": "peer-reads", "length": 12}],
        )
        client.close.assert_called_once()

    def test_a_broker_that_is_not_redis_is_unknown_and_never_dialled(self):
        with patch.object(selectors_health, "_broker_client") as dialled:
            report = selectors_health.queues()

        dialled.assert_not_called()
        self.assertEqual(report["reason"], "not_redis")
        self.assertEqual([queue["length"] for queue in report["queues"]], [None])

    @override_settings(CELERY_BROKER_URL="redis://broker.example:6379/0")
    def test_the_peer_queue_is_only_asked_for_when_one_is_set(self):
        client = MagicMock()
        client.llen.return_value = 0
        with patch.object(selectors_health, "_broker_client", return_value=client):
            selectors_health.queues()

        client.llen.assert_called_once_with("celery")


class TaskRunTests(HealthTestCase):
    def setUp(self):
        super().setUp()
        self.client.force_login(a_superuser())

    def rows(self):
        return {row["name"]: row for row in selectors_health.beat_tasks()}

    def test_a_task_never_seen_run_is_said_so_and_not_called_late(self):
        row = self.rows()["sweep-farewells"]
        self.assertIsNone(row["last_at"])
        self.assertFalse(row["overdue"])
        self.assertContains(the_page(self.client), "No run recorded yet")

    def test_a_finished_run_is_recorded_through_the_signal_and_shown(self):
        task_postrun.send(sender=sweep_farewells, state="SUCCESS")

        row = self.rows()["sweep-farewells"]
        self.assertTrue(row["last_ok"])
        self.assertFalse(row["overdue"])
        self.assertEqual(row["interval"], timedelta(seconds=600))
        page = the_page(self.client)
        self.assertContains(page, "On time")
        self.assertContains(page, "10\u00a0minutes")
        self.assertContains(page, "30 seconds")

    def test_a_task_run_by_celery_is_recorded_without_any_signal_sent_by_hand(self):
        sweep_farewells.apply()

        self.assertTrue(self.rows()["sweep-farewells"]["last_ok"])

    def test_a_failed_run_is_shown_as_failed(self):
        task_failure.send(sender=sweep_farewells)
        task_postrun.send(sender=sweep_farewells, state="FAILURE")

        self.assertFalse(self.rows()["sweep-farewells"]["last_ok"])
        self.assertContains(the_page(self.client), "Last run failed")

    def test_a_task_that_has_not_run_for_longer_than_its_rhythm_is_overdue(self):
        long_ago = timezone.now() - timedelta(hours=2)
        cache.set(KEY % SWEEP, {"at": long_ago.isoformat(), "ok": True}, timeout=None)

        self.assertTrue(self.rows()["sweep-farewells"]["overdue"])
        self.assertContains(the_page(self.client), "Overdue")

    def test_a_daily_task_is_overdue_only_once_a_whole_day_has_been_missed(self):
        name = "moviebuff.tasks.warm_calendar"
        cache.set(
            KEY % name, {"at": (timezone.now() - timedelta(minutes=1)).isoformat(), "ok": True}
        )
        self.assertFalse(self.rows()["warm-calendar"]["overdue"])
        self.assertEqual(self.rows()["warm-calendar"]["interval"], timedelta(days=1))

        cache.set(KEY % name, {"at": (timezone.now() - timedelta(days=3)).isoformat(), "ok": True})
        self.assertTrue(self.rows()["warm-calendar"]["overdue"])

    def on_a_crontab(self, schedule):
        entry = {"daily": {"task": "moviebuff.tasks.warm_calendar", "schedule": schedule}}
        return override_settings(CELERY_BEAT_SCHEDULE=entry)

    def test_a_daily_task_that_ran_on_time_is_not_overdue_later_that_day(self):
        name = "moviebuff.tasks.warm_calendar"
        zone = crontab().tz
        ran = datetime(2026, 11, 8, 5, 13, 10, tzinfo=zone)
        cache.set(KEY % name, {"at": ran.astimezone(UTC).isoformat(), "ok": True})
        asked = (
            (datetime(2026, 11, 8, 12, 0, tzinfo=zone), False),
            (datetime(2026, 11, 9, 4, 59, tzinfo=zone), False),
            (datetime(2026, 11, 9, 5, 20, tzinfo=zone), True),
        )

        for now, overdue in asked:
            with (
                self.subTest(now=now),
                self.on_a_crontab(crontab(hour=5, minute=13, nowfun=lambda at=now: at)),
            ):
                self.assertEqual(self.rows()["daily"]["overdue"], overdue)

    def test_a_crontab_says_its_rhythm_whatever_the_time_it_is_asked_at(self):
        zone = crontab().tz
        rhythms = (
            (crontab(minute=37), timedelta(hours=1)),
            (crontab(hour=5, minute=13), timedelta(days=1)),
        )
        asked_at = datetime(2026, 11, 8, 2, 0, tzinfo=zone)
        for schedule, expected in rhythms:
            # Celery reads its own clock a moment after ours, which landed the second step on the
            # first's run.
            ticking = type(schedule)(
                *schedule.__reduce__()[1],
                nowfun=lambda: asked_at + timedelta(microseconds=5),
            )
            with (
                self.subTest(schedule=schedule),
                patch.object(selectors_health.timezone, "now", return_value=asked_at),
                self.on_a_crontab(ticking),
            ):
                self.assertEqual(self.rows()["daily"]["interval"], expected)

    def test_a_crontab_rhythm_reads_in_words(self):
        with self.on_a_crontab(crontab(minute=37)):
            page = the_page(self.client)

        self.assertContains(page, "1\u00a0hour")
        self.assertNotContains(page, "0 seconds")

    def test_a_task_off_the_schedule_is_not_recorded(self):
        task_postrun.send(sender=refresh_remote_states, state="SUCCESS")

        self.assertIsNone(cache.get(KEY % refresh_remote_states.name))

    def test_a_cache_that_cannot_be_written_does_not_fail_the_task(self):
        with patch("moviebuff.task_runs.cache.set", side_effect=OSError("full")):
            task_postrun.send(sender=sweep_farewells, state="SUCCESS")


class BacklogTests(HealthTestCase):
    def setUp(self):
        super().setUp()
        self.member = a_member("alice")
        self.actor = self.member.fediactor
        self.client.force_login(a_superuser())

    def inbox_row(self, status, *, minutes_old, retry_count=0, tried_minutes_ago=None):
        row = FediInboxActivity.objects.create(
            actor=self.actor, body="{}", status=status, retry_count=retry_count
        )
        tried = minutes_old if tried_minutes_ago is None else tried_minutes_ago
        FediInboxActivity.objects.filter(pk=row.pk).update(
            created_at=timezone.now() - timedelta(minutes=minutes_old),
            updated_at=timezone.now() - timedelta(minutes=tried),
        )

    def test_the_inbox_backlog_counts_only_what_has_waited_over_five_minutes(self):
        self.inbox_row(FediInboxActivity.RECEIVED, minutes_old=6)
        self.inbox_row(FediInboxActivity.RECEIVED, minutes_old=1)
        self.inbox_row(FediInboxActivity.PROCESSED, minutes_old=60)
        self.inbox_row(FediInboxActivity.HELD, minutes_old=60)

        counted = selectors_health.inbox()

        self.assertEqual(counted["backlog"], {"n": 1, "more": False})
        self.assertEqual(counted["held"], {"n": 1, "more": False})

    def test_a_delivery_waiting_for_its_senders_key_is_late_only_past_its_next_try(self):
        self.inbox_row(
            FediInboxActivity.RECEIVED, minutes_old=50, retry_count=6, tried_minutes_ago=4
        )
        self.inbox_row(
            FediInboxActivity.RECEIVED, minutes_old=90, retry_count=6, tried_minutes_ago=40
        )

        self.assertEqual(selectors_health.inbox()["backlog"], {"n": 1, "more": False})

    def test_a_count_past_its_ceiling_says_there_is_more(self):
        for _ in range(3):
            self.inbox_row(FediInboxActivity.HELD, minutes_old=1)

        with patch.object(selectors_health, "COUNT_CAP", 2):
            counted = selectors_health.inbox()

        self.assertEqual(counted["held"], {"n": 2, "more": True})

    def test_deliveries_failed_or_stuck_in_the_queue_are_counted(self):
        follower = FediFollower.objects.create(
            actor=self.actor,
            remote_actor_id="https://peer.example/users/bob",
            inbox="https://peer.example/inbox",
            state=FediFollower.ACCEPTED,
        )
        for n, status in enumerate(
            [FediDelivery.FAILED, FediDelivery.QUEUED, FediDelivery.QUEUED, FediDelivery.SENT]
        ):
            post = FediActivity.objects.create(
                actor=self.actor, ap_id=f"https://example.com/a/{n}", type="Create", payload={}
            )
            FediDelivery.objects.create(activity=post, follower=follower, status=status)
        stuck = FediDelivery.objects.filter(status=FediDelivery.QUEUED).first()
        FediDelivery.objects.filter(pk=stuck.pk).update(
            created_at=timezone.now() - timedelta(hours=2)
        )

        counted = selectors_health.deliveries()

        self.assertEqual(counted["failed"]["n"], 1)
        self.assertEqual(counted["stuck"]["n"], 1)

    def test_a_server_whose_deliveries_are_paused_is_listed_with_its_page(self):
        FediServer.objects.create(host="slow.example", delivery_paused_at=timezone.now())
        FediServer.objects.create(host="fine.example")

        page = the_page(self.client)

        self.assertContains(page, reverse("moderation_server", args=["slow.example"]))
        self.assertNotContains(page, "fine.example")


class UnreadableProbeTests(HealthTestCase):
    def test_a_probe_that_fails_is_said_so_on_its_own_line_only(self):
        def database_size():
            raise RuntimeError("no statistics")

        probes = tuple(
            database_size if probe.__name__ == "database_size" else probe
            for probe in selectors_health.PROBES
        )
        self.client.force_login(a_superuser())
        with (
            patch.object(selectors_health, "PROBES", probes),
            self.assertLogs("moderation.selectors_health", "ERROR"),
        ):
            page = the_page(self.client)

        self.assertEqual(page.status_code, 200)
        self.assertFalse(page.context["report"]["database_size"].readable)
        self.assertTrue(page.context["report"]["versions"].readable)
        self.assertContains(page, "Could not be read.")
        self.assertContains(page, "Celery")


class MigrationTests(HealthTestCase):
    def setUp(self):
        super().setUp()
        self.client.force_login(a_superuser())

    def test_every_migration_applied_is_said_so(self):
        self.assertContains(the_page(self.client), "Every migration is applied.")

    def test_migrations_waiting_are_listed(self):
        executor = MagicMock()
        executor.migration_plan.return_value = [
            (SimpleNamespace(app_label="fedi", name="0999_something_new"), False),
            (SimpleNamespace(app_label="fedi", name="0998_undone"), True),
        ]
        with patch.object(selectors_health, "MigrationExecutor", return_value=executor):
            page = the_page(self.client)

        self.assertContains(page, "fedi.0999_something_new")
        self.assertNotContains(page, "0998_undone")


class ConfigurationTests(HealthTestCase):
    def setUp(self):
        super().setUp()
        self.client.force_login(a_superuser())

    def states(self):
        return {item["key"]: item for item in selectors_health.configuration()}

    @override_settings(EMAIL_HOST="", WEBPUSH_ENABLED=False)
    def test_what_is_missing_is_named(self):
        page = the_page(self.client)

        self.assertEqual(self.states()["email"]["state"], "warn")
        self.assertContains(page, "EMAIL_HOST is not set")
        self.assertContains(page, "Web Push is off")

    @override_settings(EMAIL_HOST="smtp.example", WEBPUSH_ENABLED=True)
    def test_what_is_set_is_said_to_be_fine(self):
        self.assertEqual(self.states()["email"]["state"], "ok")
        self.assertEqual(self.states()["web_push"]["state"], "ok")

    def test_trusted_proxies_matter_in_production_only(self):
        with override_settings(DJANGO_ENV="production", TRUSTED_PROXIES=[]):
            self.assertEqual(self.states()["trusted_proxies"]["state"], "warn")
        with override_settings(DJANGO_ENV="development", TRUSTED_PROXIES=[]):
            self.assertEqual(self.states()["trusted_proxies"]["state"], "na")
        with override_settings(DJANGO_ENV="production", TRUSTED_PROXIES=["127.0.0.1"]):
            self.assertEqual(self.states()["trusted_proxies"]["state"], "ok")

    @override_settings(FEDI_SIGNED_FETCH_ENABLED=False, ACTIVITYPUB_ENABLED=False)
    def test_federation_switched_off_is_a_warning(self):
        self.assertEqual(self.states()["signed_fetch"]["state"], "warn")
        self.assertEqual(self.states()["activitypub"]["state"], "warn")

    def test_a_directory_is_checked_for_existing_and_being_writable(self):
        with tempfile.TemporaryDirectory() as made:
            with override_settings(EXPORT_DIR=Path(made)):
                self.assertEqual(self.states()["export_dir"]["state"], "ok")
            with override_settings(EXPORT_DIR=Path(made) / "absent"):
                item = self.states()["export_dir"]
                self.assertEqual((item["state"], item["problem"]), ("warn", "missing"))
                self.assertContains(the_page(self.client), "does not exist")
            with (
                override_settings(EXPORT_DIR=Path(made)),
                patch("moderation.selectors_health.os.access", return_value=False),
            ):
                self.assertEqual(self.states()["export_dir"]["problem"], "read_only")

    def test_a_cache_not_kept_in_files_is_not_applicable(self):
        self.assertEqual(self.states()["cache_dir"]["state"], "na")

    def test_the_deployment_checks_are_listed_by_id_and_message(self):
        found = [
            Warning("Something is lax", id="security.W999"),
            Error("Something is broken", id="security.E999"),
            Warning("Silenced on purpose", id="security.W005"),
        ]
        with (
            patch.object(selectors_health, "run_checks", return_value=found),
            override_settings(SILENCED_SYSTEM_CHECKS=["security.W005"]),
        ):
            page = the_page(self.client)

        self.assertContains(page, "security.W999")
        self.assertContains(page, "Something is lax")
        self.assertContains(page, "security.E999")
        self.assertNotContains(page, "Silenced on purpose")


class DiskTests(HealthTestCase):
    def test_the_free_space_of_the_exports_directory_is_read_from_its_nearest_parent(self):
        with tempfile.TemporaryDirectory() as made:
            with override_settings(EXPORT_DIR=Path(made) / "not" / "yet"):
                rows = selectors_health.disks()

        self.assertEqual([row["key"] for row in rows], ["export_dir"])
        self.assertGreater(rows[0]["total"], 0)

    def test_little_room_left_is_flagged(self):
        usage = SimpleNamespace(total=100 * 1024**3, used=0, free=2 * 1024**3)
        with patch.object(selectors_health.shutil, "disk_usage", return_value=usage):
            self.assertTrue(selectors_health.disks()[0]["low"])


class ReportCacheTests(HealthTestCase):
    def test_the_report_is_kept_for_a_minute(self):
        self.client.force_login(a_superuser())
        FediServer.objects.create(host="first.example", delivery_paused_at=timezone.now())
        the_page(self.client)
        FediServer.objects.create(host="second.example", delivery_paused_at=timezone.now())

        self.assertNotContains(the_page(self.client), "second.example")

        cache.clear()
        self.assertContains(the_page(self.client), "second.example")

    # Outside the recap's window, whose banner reads more.
    @patch("recap.context_processors.banner", lambda user, today: None)
    def test_the_page_costs_a_bounded_number_of_queries(self):
        self.client.force_login(a_superuser())
        the_page(self.client)
        cache.clear()
        with CaptureQueriesContext(connection) as fresh:
            the_page(self.client)
        with CaptureQueriesContext(connection) as kept:
            the_page(self.client)

        # A savepoint per probe costs two statements each; deliveries read the last hour and the
        # stalled.
        self.assertLessEqual(len(fresh), 34 + 2 * len(selectors_health.PROBES) + 2)
        self.assertLessEqual(len(kept), 13)
