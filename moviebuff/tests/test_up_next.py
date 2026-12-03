"""The page of what a member watches next."""

import datetime
from unittest.mock import patch

from django.contrib.auth import get_user_model
from django.core.cache import cache
from django.db import connection
from django.test import TestCase
from django.test.utils import CaptureQueriesContext
from django.urls import reverse
from django.utils import timezone

from moviebuff.viewing_dates import Precision
from movies.models import Movie, MovieRelease, Watched, Watchlist
from tv.models import TvEpisode, TvSeason, TvShow, TvWatch, TvWatchlist
from tv.services.entries import mark_watched, tick
from users.models import get_or_create_profile


def _days(n):
    return timezone.localdate() + datetime.timedelta(days=n)


def _series(tmdb_id, title, *, aired=4, ahead=0):
    show = TvShow.objects.create(tmdb_id=tmdb_id, title=title, first_air_date=_days(-60))
    season = TvSeason.objects.create(
        show=show, season_number=1, episode_count=aired + ahead, air_date=_days(-60)
    )
    episodes = [
        TvEpisode.objects.create(
            season=season, episode_number=n, name=f"Part {chr(64 + n)}", air_date=_days(-60 + n)
        )
        for n in range(1, aired + 1)
    ]
    episodes += [
        TvEpisode.objects.create(season=season, episode_number=aired + n, air_date=_days(7 * n))
        for n in range(1, ahead + 1)
    ]
    return show, episodes


class UpNextPageTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        cls.user = get_user_model().objects.create_user("alice", password="pwd")
        profile = get_or_create_profile(cls.user)
        profile.country = "FR"
        profile.save()
        cls.url = reverse("up_next")

    def setUp(self):
        cache.clear()
        self.client.force_login(self.user)

    def watch(self, *episodes, days_ago=0):
        for episode in episodes:
            tick(self.user, episode)
        TvWatch.objects.filter(user=self.user, episode__in=episodes).update(
            watched_date=timezone.now() - datetime.timedelta(days=days_ago)
        )

    def test_a_guest_is_sent_to_sign_in(self):
        self.client.logout()

        response = self.client.get(self.url)

        self.assertEqual(response.status_code, 302)
        self.assertIn(reverse("login"), response["Location"])

    def test_the_bar_leads_here(self):
        body = self.client.get(self.url).content.decode()

        self.assertIn(f'href="{self.url}" aria-current="page"', body)

    def test_each_series_under_way_offers_its_next_episode_most_recent_first(self):
        old, old_eps = _series(1, "Old")
        new, new_eps = _series(2, "New")
        self.watch(old_eps[0], days_ago=10)
        self.watch(*new_eps[:2], days_ago=1)

        body = self.client.get(self.url).content.decode()

        self.assertLess(body.index(">New<"), body.index(">Old<"))
        self.assertIn("S01E03", body)
        self.assertIn("Part C", body)
        self.assertIn(reverse("tv_quick_watch", args=["episode", new_eps[2].id]), body)
        self.assertIn("2 episodes left", body)

    def test_one_left_has_no_count(self):
        show, episodes = _series(1, "Nearly", aired=3)
        self.watch(*episodes[:2])

        body = self.client.get(self.url).content.decode()

        self.assertIn("S01E03", body)
        self.assertNotIn("episode left", body)
        self.assertNotIn("episodes left", body)

    def test_a_series_with_nothing_out_to_watch_is_not_listed(self):
        show, episodes = _series(1, "Waiting", aired=2, ahead=2)
        self.watch(*episodes[:2])

        body = self.client.get(self.url).content.decode()

        self.assertNotIn("Waiting", body)
        self.assertNotIn(reverse("tv_quick_watch", args=["episode", episodes[2].id]), body)

    def test_the_tick_comes_back_here_with_the_next_one(self):
        show, episodes = _series(1, "Weekly")
        self.watch(episodes[0])

        response = self.client.post(
            reverse("tv_quick_watch", args=["episode", episodes[1].id]),
            {"from": "up_next"},
            HTTP_HX_REQUEST="true",
        )

        self.assertRedirects(response, self.url)
        self.assertTrue(TvWatch.objects.filter(user=self.user, episode=episodes[1]).exists())
        self.assertIn("S01E03", self.client.get(self.url).content.decode())

    def test_the_count_opens_the_catch_up_from_the_next_one_on(self):
        show, episodes = _series(1, "Weekly")
        self.watch(episodes[0])
        catch_up = reverse("tv_catch_up", args=["show", show.id])

        body = self.client.get(catch_up + "?from=up_next", HTTP_HX_REQUEST="true").content.decode()

        self.assertNotIn("S01E01", body)
        self.assertEqual(body.count(" checked"), 3)
        self.assertIn('name="from" value="up_next"', body)

        response = self.client.post(
            catch_up,
            {
                "watched_date": timezone.localdate().isoformat(),
                "date_order": "ymd",
                "visibility": "public",
                "episode": [episodes[1].id, episodes[2].id],
                "from": "up_next",
            },
        )

        self.assertRedirects(response, self.url)
        self.assertEqual(TvWatch.objects.filter(user=self.user, episode__isnull=False).count(), 3)

    def test_the_page_costs_the_same_however_many_series(self):
        def queries():
            with CaptureQueriesContext(connection) as seen:
                self.client.get(self.url)
            return len(seen)

        def premiere(tmdb_id):
            show, _episodes = _series(tmdb_id, f"P{tmdb_id}")
            TvShow.objects.filter(pk=show.pk).update(first_air_date=_days(-3))
            TvWatchlist.objects.create(user=self.user, show=show)

        show, episodes = _series(1, "First")
        self.watch(episodes[0])
        Watchlist.objects.create(user=self.user, movie=Movie.objects.create(tmdb_id=9, title="F"))
        premiere(20)
        self.client.get(self.url)
        one = queries()
        for tmdb_id in (2, 3, 4):
            _show, more = _series(tmdb_id, f"S{tmdb_id}")
            self.watch(more[0])
            premiere(20 + tmdb_id)
        movie = Movie.objects.create(tmdb_id=10, title="G")
        MovieRelease.objects.create(movie=movie, country="FR", kind="cinema", day=_days(-3))
        Watchlist.objects.create(user=self.user, movie=movie)

        with self.assertNumQueries(one):
            self.client.get(self.url)

    def test_the_count_and_the_catch_up_agree_on_a_series_marked_watched_before(self):
        show, episodes = _series(1, "Back")
        two = TvSeason.objects.create(
            show=show, season_number=2, episode_count=4, air_date=_days(-20)
        )
        later = [
            TvEpisode.objects.create(season=two, episode_number=n, air_date=_days(-20 + n))
            for n in range(1, 5)
        ]
        mark_watched(
            self.user,
            show,
            watched_date=timezone.now() - datetime.timedelta(days=50),
            watched_precision=Precision.DAY,
        )
        self.watch(later[1])
        catch_up = reverse("tv_catch_up", args=["show", show.id])

        page = self.client.get(self.url).content.decode()
        body = self.client.get(catch_up + "?from=up_next", HTTP_HX_REQUEST="true").content.decode()

        self.assertIn("S02E03", page)
        self.assertIn("2 episodes left", page)
        self.assertNotIn("S02E01", body)
        self.assertEqual(body.count(" checked"), 2)

    def test_the_catch_up_reads_in_the_season_the_count_reaches(self):
        show, episodes = _series(1, "Long", aired=3)
        TvSeason.objects.create(show=show, season_number=2, episode_count=2, air_date=_days(-10))
        self.watch(episodes[0])

        def read_in(series, number, **_kwargs):
            season = TvSeason.objects.get(show=series, season_number=number)
            for n in (1, 2):
                TvEpisode.objects.create(season=season, episode_number=n, air_date=_days(-10))
            return season

        catch_up = reverse("tv_catch_up", args=["show", show.id]) + "?from=up_next"
        page = self.client.get(self.url).content.decode()
        with patch("tv.views.ensure_season", side_effect=read_in):
            body = self.client.get(catch_up, HTTP_HX_REQUEST="true").content.decode()

        self.assertIn("4 episodes left", page)
        self.assertEqual(body.count(" checked"), 4)


class JustOutTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        cls.user = get_user_model().objects.create_user("alice", password="pwd")
        profile = get_or_create_profile(cls.user)
        profile.country = "FR"
        profile.save()
        cls.url = reverse("up_next")

    def setUp(self):
        cache.clear()
        self.client.force_login(self.user)

    def film(self, tmdb_id, title, **released):
        movie = Movie.objects.create(tmdb_id=tmdb_id, title=title, **released)
        Watchlist.objects.create(user=self.user, movie=movie)
        return movie

    def test_a_film_out_lately_where_the_member_lives(self):
        movie = self.film(1, "Fresh")
        MovieRelease.objects.create(movie=movie, country="FR", kind="digital", day=_days(-5))
        MovieRelease.objects.create(movie=movie, country="FR", kind="cinema", day=_days(-80))

        body = self.client.get(self.url).content.decode()

        self.assertIn("Start watching", body)
        self.assertIn("Fresh", body)
        self.assertIn("Streaming", body)
        self.assertNotIn("In cinemas", body)

    def test_a_film_out_long_ago_or_still_to_come_or_seen_is_not(self):
        old = self.film(1, "Old")
        MovieRelease.objects.create(movie=old, country="FR", kind="cinema", day=_days(-40))
        ahead = self.film(2, "Ahead")
        MovieRelease.objects.create(movie=ahead, country="FR", kind="cinema", day=_days(3))
        seen = self.film(3, "Seen")
        MovieRelease.objects.create(movie=seen, country="FR", kind="cinema", day=_days(-3))
        Watched.objects.create(user=self.user, movie=seen, watched_date=timezone.now())
        elsewhere = self.film(4, "Elsewhere")
        MovieRelease.objects.create(movie=elsewhere, country="US", kind="cinema", day=_days(-3))
        MovieRelease.objects.create(movie=elsewhere, country="FR", kind="cinema", day=_days(20))

        body = self.client.get(self.url).content.decode()

        self.assertNotIn("Start watching", body)

    def test_titles_out_the_same_day_read_in_alphabetical_order(self):
        for tmdb_id, title in ((1, "Zodiac"), (2, "Arrival")):
            movie = self.film(tmdb_id, title)
            MovieRelease.objects.create(movie=movie, country="FR", kind="digital", day=_days(-2))

        body = self.client.get(self.url).content.decode()

        self.assertLess(body.index(">Arrival<"), body.index(">Zodiac<"))

    def test_a_film_with_no_date_here_is_read_by_its_first_anywhere(self):
        self.film(1, "Anywhere", release_date=_days(-2))

        self.assertIn("Anywhere", self.client.get(self.url).content.decode())

    def test_a_series_that_just_started_offers_its_first_episode(self):
        show, episodes = _series(1, "Premiere")
        TvShow.objects.filter(pk=show.pk).update(first_air_date=_days(-3))
        TvWatchlist.objects.create(user=self.user, show=show)

        body = self.client.get(self.url).content.decode()

        self.assertIn("Premiere", body)
        self.assertIn(reverse("tv_quick_watch", args=["episode", episodes[0].id]), body)

    def test_an_undated_first_episode_waits_for_its_season(self):
        show = TvShow.objects.create(
            tmdb_id=3, title="Undated", first_air_date=_days(-3), status="In Production"
        )
        season = TvSeason.objects.create(
            show=show, season_number=1, episode_count=8, air_date=_days(10)
        )
        first = TvEpisode.objects.create(season=season, episode_number=1)
        TvWatchlist.objects.create(user=self.user, show=show)

        body = self.client.get(self.url).content.decode()

        self.assertIn("Undated", body)
        self.assertNotIn(reverse("tv_quick_watch", args=["episode", first.id]), body)

    def test_a_series_started_or_not_yet_out_is_not(self):
        started, episodes = _series(1, "Started")
        TvShow.objects.filter(pk=started.pk).update(first_air_date=_days(-3))
        TvWatchlist.objects.create(user=self.user, show=started)
        tick(self.user, episodes[0])
        later = TvShow.objects.create(tmdb_id=2, title="Later", first_air_date=_days(4))
        TvWatchlist.objects.create(user=self.user, show=later)

        body = self.client.get(self.url).content.decode()

        self.assertNotIn("Start watching", body)
