"""Where a member stands in a series, as far as spoiling it goes."""

from datetime import timedelta

from django.contrib.auth import get_user_model
from django.contrib.auth.models import AnonymousUser
from django.test import TestCase
from django.utils import timezone

from tv.models import TvEpisode, TvSeason, TvShow
from tv.services import quick_watch, set_progress, set_watchlist
from tv.spoilers import positions


class PositionsTests(TestCase):
    def setUp(self):
        self.user = get_user_model().objects.create_user("alice", password="pwd")
        self.show = TvShow.objects.create(tmdb_id=1, title="The Leftovers")
        aired = timezone.localdate() - timedelta(days=30)
        self.seasons = {}
        for number, held in ((0, 2), (1, 3), (2, 3), (3, 3)):
            season = TvSeason.objects.create(
                show=self.show, season_number=number, episode_count=held
            )
            for n in range(1, held + 1):
                TvEpisode.objects.create(season=season, episode_number=n, air_date=aired)
            self.seasons[number] = season

    def episode(self, season, number):
        return self.seasons[season].episodes.get(episode_number=number)

    def position(self):
        return positions(self.user).get(self.show.id)

    def test_a_series_nobody_means_to_see_is_not_guarded(self):
        self.assertIsNone(self.position())

    def test_a_series_on_the_watchlist_is_guarded_from_its_first_episode(self):
        set_watchlist(self.user, self.show)

        position = self.position()
        self.assertTrue(position.is_behind(1, 1))
        self.assertEqual(position.label, "")

    def test_a_season_on_the_watchlist_guards_its_series(self):
        set_watchlist(self.user, self.seasons[2])

        self.assertTrue(self.position().is_behind(2, 1))

    def test_what_comes_after_the_furthest_episode_is_ahead(self):
        quick_watch(self.user, self.episode(2, 2))

        position = self.position()
        self.assertTrue(position.is_behind(2, 3))
        self.assertTrue(position.is_behind(3, 1))
        self.assertEqual(position.label, "S02E02")

    def test_an_episode_skipped_on_the_way_is_not_ahead(self):
        quick_watch(self.user, self.episode(2, 2))

        self.assertFalse(self.position().is_behind(1, 2))

    def test_a_season_is_ahead_until_the_member_is_past_it(self):
        quick_watch(self.user, self.episode(2, 2))

        position = self.position()
        self.assertFalse(position.is_behind(1))
        self.assertTrue(position.is_behind(2))

    def test_a_season_seen_to_the_end_is_not_ahead(self):
        for n in (1, 2, 3):
            quick_watch(self.user, self.episode(2, n))

        self.assertFalse(self.position().is_behind(2))

    def test_the_series_itself_is_never_ahead(self):
        set_watchlist(self.user, self.show)

        self.assertFalse(self.position().is_behind(None))

    def test_a_special_is_ahead_until_it_is_seen(self):
        quick_watch(self.user, self.episode(3, 3))
        quick_watch(self.user, self.episode(0, 1))

        position = self.position()
        self.assertFalse(position.is_behind(0, 1))
        self.assertTrue(position.is_behind(0, 2))

    def test_a_series_seen_to_the_end_is_not_guarded(self):
        set_progress(self.user, self.show, "watched")
        set_watchlist(self.user, self.show)

        self.assertIsNone(self.position())

    def test_a_dropped_series_is_not_guarded(self):
        set_progress(self.user, self.show, "dropped")

        self.assertIsNone(self.position())

    def test_a_guest_is_guarded_on_nothing(self):
        self.assertEqual(positions(AnonymousUser()), {})
