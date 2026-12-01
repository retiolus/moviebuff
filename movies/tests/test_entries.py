"""The film door: where every entry came from, and what a member took back."""

import datetime
from unittest import mock

from django.contrib.auth.models import User
from django.db import IntegrityError, transaction
from django.test import TestCase, override_settings
from django.urls import reverse
from django.utils import timezone

from moviebuff.viewing_dates import Precision
from moviebuff.viewings import SOURCE_LETTERBOXD, SOURCE_MANUAL
from movies.entries import log_viewing
from movies.models import Watched, WatchedRemoval, Watchlist
from movies.tests.test_logging import complete_movie


class RemovedViewingsLeaveATraceTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        cls.movie = complete_movie()
        cls.user = User.objects.create_user("viewer", password="pass-for-tests")
        cls.day = timezone.now() - datetime.timedelta(days=3)

    def setUp(self):
        self.client.force_login(self.user)

    def viewing(self, **fields):
        return Watched.objects.create(
            user=self.user, movie=self.movie, watched_date=self.day, **fields
        )

    def traces(self):
        return list(
            WatchedRemoval.objects.filter(user=self.user, movie=self.movie).values_list(
                "watched_date", "watched_precision", "source"
            )
        )

    def test_a_slip_deleted_in_one_press_is_remembered(self):
        entry = self.viewing(source=SOURCE_LETTERBOXD)

        self.client.post(reverse("remove_watched", args=[entry.id]))

        self.assertFalse(Watched.all_viewings.filter(pk=entry.pk).exists())
        self.assertEqual(self.traces(), [(self.day, Precision.DAY, SOURCE_LETTERBOXD)])

    def test_an_old_viewing_taken_off_is_remembered(self):
        entry = self.viewing()
        Watched.all_viewings.filter(pk=entry.pk).update(
            created_at=timezone.now() - datetime.timedelta(days=2), ap_object_id="https://x/n/1"
        )

        self.client.post(reverse("retract_watched", args=[entry.id]), {"keep": "1"})

        self.assertTrue(Watched.all_viewings.filter(pk=entry.pk, removed_at__isnull=False).exists())
        self.assertEqual(self.traces(), [(self.day, Precision.DAY, SOURCE_MANUAL)])

    def test_an_undated_viewing_is_remembered_without_a_day(self):
        entry = Watched.objects.create(
            user=self.user, movie=self.movie, watched_date=None, watched_precision=Precision.UNKNOWN
        )

        self.client.post(reverse("remove_watched", args=[entry.id]))

        self.assertEqual(self.traces(), [(None, Precision.UNKNOWN, SOURCE_MANUAL)])

    def test_the_trace_goes_with_the_account(self):
        entry = self.viewing()
        self.client.post(reverse("remove_watched", args=[entry.id]))

        self.user.delete()

        self.assertFalse(WatchedRemoval.objects.exists())


class GradeDateTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        cls.movie = complete_movie()
        cls.movie.refresh_from_db()
        cls.user = User.objects.create_user("viewer", password="pass-for-tests")
        cls.day = timezone.now() - datetime.timedelta(days=300)

    def log(self, entry, *, day=None, rating=4.0, imported=False):
        return log_viewing(
            self.user,
            entry,
            watched_date=day or self.day,
            watched_precision=Precision.DAY,
            rating=rating,
            review="",
            spoiler=False,
            visibility=entry.visibility,
            imported=imported,
        )

    def test_a_grade_is_dated_when_given_and_kept_through_a_new_day(self):
        before = timezone.now()
        entry = self.log(Watched(user=self.user, movie=self.movie))
        given = entry.graded_at

        redated = self.log(Watched.objects.get(pk=entry.pk), day=self.day + datetime.timedelta(1))

        self.assertGreaterEqual(given, before)
        self.assertEqual(redated.graded_at, given)

    def test_a_grade_taken_off_loses_its_date(self):
        entry = self.log(Watched(user=self.user, movie=self.movie))

        self.assertIsNone(self.log(Watched.objects.get(pk=entry.pk), rating=None).graded_at)

    def test_a_grade_an_import_brought_is_not_dated(self):
        entry = self.log(Watched(user=self.user, movie=self.movie), imported=True)

        self.assertIsNone(entry.graded_at)


class WatchlistProvenanceTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        cls.movie = complete_movie()
        cls.user = User.objects.create_user("viewer", password="pass-for-tests")

    def test_a_film_put_on_the_watchlist_here_says_so(self):
        self.client.force_login(self.user)

        self.client.post(reverse("add_watchlist", args=[self.movie.id]))

        self.assertEqual(Watchlist.objects.get(user=self.user).source, SOURCE_MANUAL)

    def test_a_film_is_never_twice_on_the_same_watchlist(self):
        Watchlist.objects.create(user=self.user, movie=self.movie)

        with self.assertRaises(IntegrityError), transaction.atomic():
            Watchlist.objects.create(user=self.user, movie=self.movie)

    def test_a_film_taken_off_can_go_back_on(self):
        Watchlist.objects.create(user=self.user, movie=self.movie, removed_at=timezone.now())

        Watchlist.objects.create(user=self.user, movie=self.movie)

        self.assertEqual(Watchlist.objects.live().filter(user=self.user).count(), 1)


@override_settings(ACTIVITYPUB_ENABLED=True, ACTIVITYPUB_DOMAIN="https://example.com")
class WatchlistNoteLeavesAfterTheRowTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        cls.movie = complete_movie()
        cls.user = User.objects.create_user("viewer", password="pass-for-tests")
        cls.user.userprofile.fedi_enabled = True
        cls.user.userprofile.save()

    def test_the_note_leaves_only_once_the_row_is_committed(self):
        # Sent from inside the gesture, the note could reach a worker before its row was committed.
        self.client.force_login(self.user)
        with mock.patch("fedi.utils.enqueue_fanout") as fanout:
            with self.captureOnCommitCallbacks() as pending:
                self.client.post(reverse("add_watchlist", args=[self.movie.id]))
            fanout.assert_not_called()
            for callback in pending:
                callback()
        fanout.assert_called_once()
