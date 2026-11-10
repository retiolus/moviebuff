"""Running an import's long steps off the request cycle.

What is pinned down is what happens when they do not run: a job that could not
be queued, or one whose step raised, has to leave a page a member can act on
rather than a spinner that never resolves.
"""

from unittest.mock import patch

from django.contrib.auth import get_user_model
from django.test import TestCase

from imports import tasks
from imports.models import ImportJob


class QueueTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        cls.user = get_user_model().objects.create_user("member", password="x")
        cls.job = ImportJob.objects.create(user=cls.user, source="letterboxd", total=1)

    def test_a_queued_job_is_left_alone(self):
        with patch.object(tasks.scan_import, "delay") as delay:
            self.assertTrue(tasks.queue_scan(self.job))

        delay.assert_called_once_with(self.job.pk)
        self.job.refresh_from_db()
        self.assertEqual(self.job.state, ImportJob.SCANNING)

    def test_a_broker_that_is_out_leaves_something_readable(self):
        with patch.object(tasks.scan_import, "delay", side_effect=OSError("no broker")):
            self.assertFalse(tasks.queue_scan(self.job))

        self.job.refresh_from_db()
        self.assertEqual(self.job.state, ImportJob.FAILED)
        # What happened and what to do next, not a stack trace — and the raw
        # reason kept alongside it for whoever reads the row.
        self.assertIn("Try again", self.job.last_error)
        self.assertIn("no broker", self.job.last_error)

    def test_a_batch_that_leaves_work_queues_the_next_one(self):
        with (
            patch.object(tasks.services, "scan", return_value=42) as scan,
            patch.object(tasks.scan_import, "delay") as delay,
        ):
            tasks.scan_import(self.job.pk)

        scan.assert_called_once_with(self.job, limit=tasks.SCAN_BATCH)
        # A deploy or a restart between two batches costs one batch, not the job.
        delay.assert_called_once_with(self.job.pk)

    def test_the_last_batch_queues_nothing(self):
        with (
            patch.object(tasks.services, "scan", return_value=0),
            patch.object(tasks.scan_import, "delay") as delay,
        ):
            tasks.scan_import(self.job.pk)

        delay.assert_not_called()

    def test_a_step_that_raises_leaves_the_job_saying_why(self):
        with (
            patch.object(tasks.services, "scan", side_effect=RuntimeError("TMDB is out")),
            # Re-raised so the worker counts it as a failure and retries it; the
            # job is written before that, so the page is legible either way.
            self.assertRaises(RuntimeError),
        ):
            tasks.scan_import(self.job.pk)

        self.job.refresh_from_db()
        self.assertEqual(self.job.state, ImportJob.FAILED)
        self.assertIn("TMDB is out", self.job.last_error)

    def test_a_job_deleted_while_it_waited_is_not_an_error(self):
        job_id = self.job.pk
        self.job.delete()

        tasks.scan_import(job_id)
        tasks.apply_import(job_id)
