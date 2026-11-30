"""Watching a film takes it off the watchlist, unless it was put back after the viewing."""

import datetime

from django.contrib.auth.models import User
from django.core.cache import cache
from django.test import TestCase, override_settings
from django.urls import reverse
from django.utils import timezone

from fedi.models import FediActivity
from imports.sources import WATCHED, WATCHLIST
from imports.writing.films import write_movie
from moviebuff.viewing_dates import Precision, start_of
from movies.entries import log_viewing, shelve_movie
from movies.models import Watched, Watchlist

from .test_logging import complete_movie


def at(day: str) -> datetime.datetime:
    return start_of(datetime.date.fromisoformat(day), Precision.DAY)


class ImportedItem:
    """What an import hands its writer for one film, reduced to what it reads here."""

    def __init__(self, shelf, watched_date=None):
        self.shelf = shelf
        self.watched_date = watched_date
        self.viewings = []
        self.rating = None
        self.review = ""
        self.spoiler = False
        self.source_ref = ""
        self.held = ""


@override_settings(TIME_ZONE="Europe/Paris")
class WatchlistOnWatchTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        cls.movie = complete_movie()
        cls.movie.refresh_from_db()
        cls.user = User.objects.create_user("viewer", password="pass-for-tests")

    def setUp(self):
        self.client.force_login(self.user)

    def listed(self, added=None):
        entry = shelve_movie(self.user, self.movie)
        if added is not None:
            Watchlist.objects.filter(pk=entry.pk).update(added_date=added)
        return entry

    def on_the_list(self):
        return Watchlist.objects.live().filter(user=self.user, movie=self.movie).exists()

    def test_logging_it_takes_it_off_the_list(self):
        # Stored at midnight, before the entry, the day still answers it.
        self.listed(added=timezone.now())

        self.client.post(
            reverse("add_to_watched", args=[self.movie.id]),
            {"watched_date": timezone.localdate().isoformat(), "rating": "", "review": ""},
        )

        self.assertTrue(Watched.objects.filter(user=self.user, movie=self.movie).exists())
        self.assertFalse(self.on_the_list())

    def test_the_one_tap_viewing_takes_it_off_too(self):
        self.listed()

        self.client.post(reverse("add_watched", args=[self.movie.id]))

        self.assertFalse(self.on_the_list())

    def test_grading_a_viewing_is_not_seeing_the_film_again(self):
        # Put back after this morning's viewing: grading it is no rewatch.
        entry = Watched.objects.create(
            user=self.user, movie=self.movie, watched_date=timezone.now(), visibility="public"
        )
        self.listed()
        today = timezone.localdate().isoformat()

        self.client.post(
            reverse("edit_watched", args=[entry.id]),
            {"watched_date": today, "rating": "4.0", "review": ""},
        )

        entry.refresh_from_db()
        self.assertEqual(entry.rating, 4.0)
        self.assertTrue(self.on_the_list())

    def test_a_film_put_back_to_rewatch_stays_until_it_is_seen_again(self):
        Watched.objects.create(
            user=self.user, movie=self.movie, watched_date=at("2015-03-01"), visibility="public"
        )
        self.listed()
        entry = Watched.objects.get(user=self.user, movie=self.movie)
        self.assertTrue(self.on_the_list())

        self.client.post(
            reverse("edit_watched", args=[entry.id]),
            {"watched_date": timezone.localdate().isoformat(), "rating": "4.0", "review": ""},
        )
        self.assertFalse(self.on_the_list())

    def test_a_viewing_is_held_against_the_day_the_entry_was_added(self):
        added = at("2026-11-10") + datetime.timedelta(hours=20)
        cases = [
            ("the same day", at("2026-11-10"), Precision.DAY, False),
            ("the day before", at("2026-11-09"), Precision.DAY, True),
            ("in the same month", at("2026-11-01"), Precision.MONTH, False),
            ("in an earlier month", at("2026-10-01"), Precision.MONTH, True),
            ("in the same year", at("2026-01-01"), Precision.YEAR, False),
            ("in an earlier year", at("2015-01-01"), Precision.YEAR, True),
            ("on a day nobody remembers", None, Precision.UNKNOWN, True),
        ]
        for label, moment, precision, stays in cases:
            with self.subTest(label):
                Watched.all_viewings.filter(user=self.user).delete()
                Watchlist.objects.filter(user=self.user).delete()
                self.listed(added=added)

                log_viewing(
                    self.user,
                    Watched(user=self.user, movie=self.movie),
                    watched_date=moment,
                    watched_precision=precision,
                    rating=None,
                    review="",
                    spoiler=False,
                    visibility="public",
                )

                self.assertEqual(self.on_the_list(), stays)

    def test_a_member_who_switched_it_off_keeps_the_list_as_it_is(self):
        profile = self.user.userprofile
        profile.watching_clears_watchlist = False
        profile.save(update_fields=["watching_clears_watchlist"])
        self.listed()

        self.client.post(reverse("add_watched", args=[self.movie.id]))

        self.assertTrue(self.on_the_list())

    def test_an_import_copies_both_shelves_as_they_stand(self):
        write_movie(self.user, ImportedItem(WATCHLIST), self.movie, "letterboxd")
        write_movie(
            self.user,
            ImportedItem(WATCHED, watched_date=timezone.localdate()),
            self.movie,
            "letterboxd",
        )

        self.assertTrue(Watched.objects.filter(user=self.user, movie=self.movie).exists())
        self.assertTrue(self.on_the_list())


@override_settings(ACTIVITYPUB_ENABLED=True, ACTIVITYPUB_DOMAIN="https://example.com")
class WhatThePeersAreToldTests(TestCase):
    """Silent only where the viewing's note reached everyone who saw the entry."""

    @classmethod
    def setUpTestData(cls):
        cls.movie = complete_movie()
        cls.user = User.objects.create_user("viewer", password="pass-for-tests")

    def setUp(self):
        self.client.force_login(self.user)
        cache.clear()

    def watch(self, *, entry_age=datetime.timedelta(days=365), **log):
        with self.captureOnCommitCallbacks(execute=True):
            entry = shelve_movie(self.user, self.movie)
        Watchlist.objects.filter(pk=entry.pk).update(added_date=timezone.now() - entry_age)
        announced = FediActivity.objects.get(actor__user=self.user)
        with self.captureOnCommitCallbacks(execute=True):
            if log:
                self.client.post(
                    reverse("add_to_watched", args=[self.movie.id]),
                    {"rating": "", "review": "", **log},
                )
            else:
                self.client.post(reverse("add_watched", args=[self.movie.id]))
        entry.refresh_from_db()
        self.assertIsNotNone(entry.removed_at)
        announced.refresh_from_db()
        self.assertIsNone(announced.deleted_at)
        kinds = FediActivity.objects.filter(actor__user=self.user).values_list("type", flat=True)
        self.assertNotIn("Delete", kinds)
        return "Remove" in kinds

    def test_a_delivered_viewing_moves_the_film_without_a_remove(self):
        for label, age in (("an old entry", datetime.timedelta(days=30)), ("a fresh one", None)):
            with self.subTest(label):
                Watched.all_viewings.filter(user=self.user).delete()
                FediActivity.objects.all().delete()
                Watchlist.objects.all().delete()
                cache.clear()

                self.assertFalse(self.watch(entry_age=age or datetime.timedelta()))

    def test_a_viewing_kept_from_the_peers_sends_a_remove(self):
        self.assertTrue(
            self.watch(watched_date=timezone.localdate().isoformat(), visibility="direct")
        )

    def test_a_past_viewing_written_as_a_record_sends_a_remove(self):
        past = (timezone.localdate() - datetime.timedelta(days=60)).isoformat()

        self.assertTrue(self.watch(watched_date=past))
