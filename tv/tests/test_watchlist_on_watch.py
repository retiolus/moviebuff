"""The first episode seen takes a series and its season off the watchlist."""

import datetime
from unittest import mock

from django.contrib.auth import get_user_model
from django.core.cache import cache
from django.test import TestCase, override_settings
from django.urls import reverse
from django.utils import timezone

from fedi.models import FediActivity
from moviebuff.viewing_dates import Precision, start_of
from tv.models import TvEpisode, TvSeason, TvShow, TvWatchlist
from tv.services.entries import catch_up
from tv.services.viewings import quick_watch, set_watched, tick_episodes
from tv.services.watchlist import clear_watchlist_after, set_watchlist


def at(day: str) -> datetime.datetime:
    return start_of(datetime.date.fromisoformat(day), Precision.DAY)


@override_settings(TIME_ZONE="Europe/Paris")
class WatchlistOnWatchTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        cls.user = get_user_model().objects.create_user("member", password="pass-for-tests")
        cls.show = TvShow.objects.create(tmdb_id=1, title="Show", translations={})
        cls.first, cls.second = (
            TvSeason.objects.create(
                show=cls.show, season_number=n, episode_count=2, translations={}
            )
            for n in (1, 2)
        )
        cls.episodes = {
            (season.season_number, n): TvEpisode.objects.create(
                season=season, episode_number=n, air_date="2020-01-01"
            )
            for season in (cls.first, cls.second)
            for n in (1, 2)
        }

    def setUp(self):
        cache.clear()

    def listed(self, *subjects, added=None):
        for subject in subjects:
            entry = set_watchlist(self.user, subject)
            if added is not None:
                TvWatchlist.objects.filter(pk=entry.pk).update(added_date=added)

    def on_the_list(self):
        rows = TvWatchlist.objects.live().filter(user=self.user)
        return {row.subject for row in rows}

    def test_the_first_episode_takes_off_the_series_and_its_season(self):
        self.listed(self.show, self.first, self.second)

        quick_watch(self.user, self.episodes[1, 1])

        self.assertEqual(self.on_the_list(), {self.second})

    def test_a_series_marked_watched_leaves_a_season_nothing_was_seen_of(self):
        self.listed(self.show, self.first, self.second)

        set_watched(
            self.user, self.show, episodes_watched=[self.episodes[1, 1], self.episodes[1, 2]]
        )

        self.assertEqual(self.on_the_list(), {self.second})

    def test_every_way_of_seeing_an_episode_answers_the_list(self):
        today = timezone.now()
        ways = {
            "one tap on a series": lambda: quick_watch(self.user, self.show),
            "the log form": lambda: self.client.post(
                reverse("tv_log", args=["season", self.first.pk]),
                {"watched_date": timezone.localdate().isoformat(), "rating": "", "review": ""},
            ),
            "the picker": lambda: set_watched(
                self.user, self.first, episodes_watched=[self.episodes[1, 1]]
            ),
            "catching up": lambda: catch_up(self.user, [self.episodes[1, 2]], watched_date=today),
        }
        self.client.force_login(self.user)
        for way, see in ways.items():
            with self.subTest(way):
                self.user.tv_watches.all().delete()
                TvWatchlist.objects.filter(user=self.user).delete()
                self.listed(self.show, added=today)

                see()

                self.assertEqual(self.on_the_list(), set())

    def test_a_series_put_back_to_rewatch_stays_until_it_is_seen_again(self):
        set_watched(
            self.user,
            self.show,
            episodes_watched=list(self.episodes.values()),
            watched_date=at("2020-06-01"),
        )
        self.listed(self.show)
        self.assertEqual(self.on_the_list(), {self.show})

        set_watched(self.user, self.show, watched_date=timezone.now(), rating=4.0)

        self.assertEqual(self.on_the_list(), set())

    def test_grading_a_viewing_is_not_seeing_the_series_again(self):
        # The picker re-saves the day at midnight; that is no rewatch.
        quick_watch(self.user, self.show)
        self.listed(self.show)
        today = start_of(timezone.localdate(), Precision.DAY)

        set_watched(self.user, self.show, watched_date=today, rating=4.0)

        self.assertEqual(self.on_the_list(), {self.show})

    def test_an_undated_viewing_is_long_ago(self):
        self.listed(self.show)

        set_watched(self.user, self.first, watched_precision=Precision.UNKNOWN)

        self.assertEqual(self.on_the_list(), {self.show})

    def test_a_member_who_switched_it_off_keeps_the_list_as_it_is(self):
        profile = self.user.userprofile
        profile.watching_clears_watchlist = False
        profile.save(update_fields=["watching_clears_watchlist"])
        self.listed(self.show)

        quick_watch(self.user, self.episodes[1, 1])

        self.assertEqual(self.on_the_list(), {self.show})

    def test_a_catch_up_answers_the_list_once_per_season(self):
        self.listed(self.show, self.first, self.second)
        today = timezone.now()
        ticked = [self.episodes[1, 1], self.episodes[1, 2], self.episodes[2, 1]]

        with mock.patch(
            "tv.services.entries.clear_watchlist_after", wraps=clear_watchlist_after
        ) as answered:
            catch_up(self.user, ticked, watched_date=today)

        self.assertEqual(answered.call_count, 2)
        self.assertEqual(self.on_the_list(), set())

    def test_an_import_copies_both_shelves_as_they_stand(self):
        self.listed(self.show, self.first)

        set_watched(self.user, self.first, fill_only=True)
        tick_episodes(self.user, [self.episodes[2, 1]])

        self.assertEqual(self.on_the_list(), {self.show, self.first})


@override_settings(ACTIVITYPUB_ENABLED=True, ACTIVITYPUB_DOMAIN="https://example.com")
class WhatThePeersAreToldTests(TestCase):
    """Silent only for the level the viewing's delivered note is filed under."""

    @classmethod
    def setUpTestData(cls):
        cls.user = get_user_model().objects.create_user("member", password="pass-for-tests")
        cls.show = TvShow.objects.create(tmdb_id=1, title="Show", translations={})
        cls.season = TvSeason.objects.create(
            show=cls.show, season_number=1, episode_count=1, translations={}
        )
        cls.episode = TvEpisode.objects.create(
            season=cls.season, episode_number=1, air_date="2020-01-01"
        )

    def setUp(self):
        cache.clear()

    def watch(self, subject):
        with self.captureOnCommitCallbacks(execute=True):
            entries = [set_watchlist(self.user, self.show), set_watchlist(self.user, self.season)]
        announced = list(FediActivity.objects.filter(actor__user=self.user))
        with self.captureOnCommitCallbacks(execute=True):
            quick_watch(self.user, subject)
        for entry in entries:
            entry.refresh_from_db()
            self.assertIsNotNone(entry.removed_at)
        for activity in announced:
            activity.refresh_from_db()
            self.assertIsNone(activity.deleted_at)
        activities = FediActivity.objects.filter(actor__user=self.user)
        self.assertFalse(activities.filter(type="Delete").exists())
        return [activity.payload["object"] for activity in activities.filter(type="Remove")]

    def test_an_episode_tells_that_the_series_left_and_not_its_season(self):
        removed = self.watch(self.episode)

        self.assertEqual(removed, ["https://example.com" + self.show.get_absolute_url()])

    def test_a_whole_series_tells_that_its_season_left_and_not_itself(self):
        removed = self.watch(self.show)

        self.assertEqual(removed, ["https://example.com" + self.season.get_absolute_url()])

    def test_an_episode_kept_to_its_author_tells_both(self):
        with self.captureOnCommitCallbacks(execute=True):
            for subject in (self.show, self.season):
                set_watchlist(self.user, subject)
        profile = self.user.userprofile
        profile.default_visibility = "direct"
        profile.save(update_fields=["default_visibility"])

        with self.captureOnCommitCallbacks(execute=True):
            quick_watch(self.user, self.episode)

        removed = FediActivity.objects.filter(actor__user=self.user, type="Remove")
        self.assertEqual(
            {activity.payload["object"] for activity in removed},
            {"https://example.com" + s.get_absolute_url() for s in (self.show, self.season)},
        )
