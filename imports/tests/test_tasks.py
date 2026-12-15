"""Running an import's long steps off the request cycle: a failed step must leave a page a member
can act on.
"""

from unittest.mock import Mock, patch

from django.contrib.auth import get_user_model
from django.db import DatabaseError
from django.test import TestCase, override_settings
from django.utils.translation import gettext_lazy

from imports import tasks
from imports.matching import Match
from imports.models import ImportItem, ImportJob
from movies.models import Movie
from users.models import get_or_create_profile


class QueueTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        cls.user = get_user_model().objects.create_user("member", password="x")
        cls.job = ImportJob.objects.create(user=cls.user, source="letterboxd", total=1)

    def test_a_queued_job_is_left_alone(self):
        with patch.object(tasks.scan_import, "delay") as delay:
            self.assertTrue(tasks.queue_scan(self.job))

        delay.assert_called_once_with(self.job.pk, None)
        self.job.refresh_from_db()
        self.assertEqual(self.job.state, ImportJob.SCANNING)

    def test_a_broker_that_is_out_leaves_something_readable(self):
        with patch.object(tasks.scan_import, "delay", side_effect=OSError("no broker")):
            self.assertFalse(tasks.queue_scan(self.job))

        self.job.refresh_from_db()
        self.assertEqual(self.job.state, ImportJob.FAILED)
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
        delay.assert_called_once_with(self.job.pk, None)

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
            # Re-raised so the worker retries; the job is written first so the page is legible
            # either way.
            self.assertRaises(RuntimeError),
        ):
            tasks.scan_import(self.job.pk)

        self.job.refresh_from_db()
        self.assertEqual(self.job.state, ImportJob.FAILED)
        self.assertIn("TMDB is out", self.job.last_error)

    @override_settings(LANGUAGE_CODE="en")
    def test_what_a_step_writes_is_in_the_language_the_member_reads(self):
        item = ImportItem.objects.create(job=self.job, source_ref="a", kind="movie", title="Heat")
        movie = Movie.objects.create(tmdb_id=1, title="Heat", overview="")
        matcher = Mock()
        english = "Several titles match this one exactly."
        french = "Plusieurs titres correspondent exactement à celui-ci."
        # Passed by name, so the catalogue does not take this test for a source of it.
        matcher.match.return_value = Match(movie=movie, note=gettext_lazy(english))
        # The page that started it first, then the member's choice, then the server's.
        for chosen, read_in, said in (
            ("", "fr", french),
            ("fr", None, french),
            ("", None, english),
        ):
            with self.subTest(chosen=chosen, read_in=read_in):
                profile = get_or_create_profile(self.user)
                profile.language = chosen
                profile.save()
                ImportItem.objects.filter(pk=item.pk).update(
                    state=ImportItem.UNMATCHED, movie=None, note=""
                )
                ImportJob.objects.filter(pk=self.job.pk).update(state=ImportJob.SCANNING)

                with patch.object(tasks.services, "Matcher", return_value=matcher):
                    tasks.scan_import(self.job.pk, read_in)

                item.refresh_from_db()
                self.assertEqual(item.note, said)

    def test_a_step_arriving_after_the_member_finished_does_nothing(self):
        ImportItem.objects.create(
            job=self.job, source_ref="a", kind="movie", title="Heat", state=ImportItem.UNMATCHED
        )
        ImportJob.objects.filter(pk=self.job.pk).update(state=ImportJob.DONE)
        matcher = Mock()

        with patch.object(tasks.services, "Matcher", return_value=matcher):
            tasks.scan_import(self.job.pk)
            tasks.apply_import(self.job.pk)

        self.job.refresh_from_db()
        self.assertEqual(self.job.state, ImportJob.DONE)
        matcher.match.assert_not_called()

    def test_a_retry_arriving_once_a_new_part_is_being_written_does_nothing(self):
        movie = Movie.objects.create(tmdb_id=1, title="Heat", overview="")
        item = ImportItem.objects.create(
            job=self.job,
            source_ref="a",
            kind="movie",
            title="Heat",
            movie=movie,
            shelf="watched",
            state=ImportItem.MATCHED,
            selected=True,
        )
        ImportJob.objects.filter(pk=self.job.pk).update(state=ImportJob.APPLYING)

        tasks.apply_import.apply(args=[self.job.pk], retries=1)

        item.refresh_from_db()
        self.assertEqual(item.state, ImportItem.MATCHED)

    def test_a_failed_import_does_not_start_again_beside_another_open_one(self):
        ImportJob.objects.filter(pk=self.job.pk).update(state=ImportJob.FAILED)
        ImportJob.objects.create(user=self.user, source="trakt", total=1, state=ImportJob.REVIEW)
        matcher = Mock()

        # The worker's own retry, then the member's "start it again".
        with patch.object(tasks.services, "Matcher", return_value=matcher):
            tasks.scan_import.apply(args=[self.job.pk], retries=1)
            tasks.scan_import(self.job.pk)

        self.job.refresh_from_db()
        self.assertEqual(self.job.state, ImportJob.FAILED)
        matcher.match.assert_not_called()

    def test_a_job_deleted_while_it_waited_or_ran_is_not_an_error(self):
        job_id = self.job.pk

        def discarded(job, limit):
            ImportJob.objects.filter(pk=job.pk).delete()
            raise DatabaseError("Save with update_fields did not affect any rows.")

        with (
            patch.object(tasks.services, "scan", side_effect=discarded),
            patch.object(tasks.scan_import, "retry") as retry,
            self.assertLogs("imports.tasks", "INFO"),
        ):
            tasks.scan_import(job_id)

        retry.assert_not_called()
        tasks.scan_import(job_id)
        tasks.apply_import(job_id)
