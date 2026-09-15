"""A farewell nobody is carrying any more, and what comes back for it.

One Celery retry chain is the whole of a farewell's delivery: the row holds the
bytes and the signature, never a schedule. So a broker that drops the message —
a restart, a memory limit, a queue flushed by hand — leaves a ``Delete`` that was
signed, written, and then simply never said. Nothing read those rows afterwards
and nothing displayed them, so the server a member asked to be forgotten by went
on showing their posts, and the only trace was a row no page has ever drawn.
"""

import json
from datetime import timedelta
from io import StringIO
from unittest.mock import patch

from celery.exceptions import Retry
from django.conf import settings
from django.core.management import call_command
from django.test import TestCase
from django.utils import timezone

from fedi.models import FediFarewell
from fedi.services.farewell import STRANDED_AFTER, pick_up_the_stranded
from fedi.tasks import FAREWELL_WINDOW, MAX_BACKOFF_S, deliver_farewell, sweep_farewells


class PickingUpTheStrandedTests(TestCase):
    def farewell(self, *, written_ago=timedelta(0), tried_ago=None, sent=False):
        """A farewell written that long ago, last touched then, if ever."""
        row = FediFarewell.objects.create(
            actor_id="https://example.com/users/alice",
            inbox="https://remote.example/inbox",
            body=json.dumps({"type": "Delete"}),
            headers={"Date": "Mon, 15 Sep 2026 06:00:00 GMT"},
        )
        now = timezone.now()
        FediFarewell.objects.filter(pk=row.pk).update(
            created_at=now - written_ago,
            last_attempt_at=None if tried_ago is None else now - tried_ago,
            sent_at=now if sent else None,
        )
        return FediFarewell.objects.get(pk=row.pk)

    def sweep(self):
        with patch.object(deliver_farewell, "delay") as queued:
            counted = pick_up_the_stranded()
        return counted, queued

    def test_a_farewell_whose_task_died_is_handed_to_a_worker_again(self):
        row = self.farewell(written_ago=STRANDED_AFTER + timedelta(minutes=1))

        counted, queued = self.sweep()

        queued.assert_called_once_with(row.id)
        self.assertEqual(counted, {"picked_up": 1, "given_up": 0})

    def test_one_its_own_worker_is_still_retrying_is_left_alone(self):
        """Posting to an inbox a live chain is already posting to says it twice."""
        self.farewell(written_ago=timedelta(minutes=50), tried_ago=timedelta(minutes=5))

        counted, queued = self.sweep()

        queued.assert_not_called()
        self.assertEqual(counted, {"picked_up": 0, "given_up": 0})

    def test_even_past_the_window_a_live_chain_retires_its_own_row(self):
        """Deleting it underneath the worker holding it is how a task raises."""
        self.farewell(
            written_ago=FAREWELL_WINDOW + timedelta(minutes=5), tried_ago=timedelta(minutes=1)
        )

        counted, _ = self.sweep()

        self.assertTrue(FediFarewell.objects.exists())
        self.assertEqual(counted["given_up"], 0)

    def test_past_the_window_a_stranded_farewell_is_cleared_rather_than_sent(self):
        """Nothing here can re-sign it, and the row names somebody who is gone."""
        self.farewell(written_ago=FAREWELL_WINDOW + timedelta(minutes=1))

        counted, queued = self.sweep()

        queued.assert_not_called()
        self.assertFalse(FediFarewell.objects.exists())
        self.assertEqual(counted, {"picked_up": 0, "given_up": 1})

    def test_one_already_said_is_never_picked_up(self):
        self.farewell(written_ago=STRANDED_AFTER + timedelta(minutes=1), sent=True)

        counted, queued = self.sweep()

        queued.assert_not_called()
        self.assertEqual(counted, {"picked_up": 0, "given_up": 0})

    def test_sweeping_twice_does_not_post_the_same_farewell_twice(self):
        """A timer and an operator can overlap; the second pass must find nothing."""
        self.farewell(written_ago=STRANDED_AFTER + timedelta(minutes=1))

        with patch.object(deliver_farewell, "delay") as queued:
            pick_up_the_stranded()
            pick_up_the_stranded()

        self.assertEqual(queued.call_count, 1)

    def test_a_delivery_writes_down_when_it_last_tried(self):
        """What the sweep reads to tell a chain that is alive from one that is not."""
        row = self.farewell()

        with (
            patch("fedi.tasks.post_as_it_was_signed", return_value=None),
            patch.object(deliver_farewell, "retry", side_effect=Retry()),
            self.assertRaises(Retry),
        ):
            deliver_farewell(row.id)

        row.refresh_from_db()
        self.assertIsNotNone(row.last_attempt_at)

    def test_the_command_picks_up_what_the_timer_would(self):
        row = self.farewell(written_ago=STRANDED_AFTER + timedelta(minutes=1))
        out = StringIO()

        with patch.object(deliver_farewell, "delay") as queued:
            call_command("sweep_farewells", stdout=out)

        queued.assert_called_once_with(row.id)
        self.assertEqual(json.loads(out.getvalue()), {"picked_up": 1, "given_up": 0})

    def test_a_dry_run_says_what_is_waiting_and_touches_nothing(self):
        self.farewell(written_ago=STRANDED_AFTER + timedelta(minutes=1))
        out = StringIO()

        with patch.object(deliver_farewell, "delay") as queued:
            call_command("sweep_farewells", "--dry-run", stdout=out)

        queued.assert_not_called()
        said = json.loads(out.getvalue())
        self.assertEqual(said["count"], 1)
        self.assertEqual(said["stranded"][0]["verdict"], "pick up")
        self.assertIsNone(FediFarewell.objects.get().last_attempt_at)

    def test_a_live_retry_chain_never_goes_quiet_for_as_long_as_the_threshold(self):
        """Lower it under the longest backoff and the sweep posts over a live worker."""
        self.assertGreater(STRANDED_AFTER.total_seconds(), MAX_BACKOFF_S)

    def test_the_sweep_runs_on_a_clock_of_its_own(self):
        """Nothing triggers it: what it repairs is a task that was lost."""
        scheduled = settings.CELERY_BEAT_SCHEDULE["sweep-farewells"]

        self.assertEqual(scheduled["task"], sweep_farewells.name)
        self.assertLess(scheduled["schedule"], FAREWELL_WINDOW.total_seconds())
