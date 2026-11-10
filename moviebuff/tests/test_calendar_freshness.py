"""Walking the shelves for dates that are due, which no page ever does."""

import datetime
from unittest.mock import Mock, patch

from celery.schedules import crontab
from django.conf import settings
from django.contrib.auth.models import User
from django.core.cache import cache
from django.test import SimpleTestCase, TestCase
from django.utils import timezone

from moviebuff import tasks
from moviebuff.calendar_freshness import NEAR_TTL, due_films, due_shows, queue_warm, warm
from movies.models import Movie, Watchlist
from tv.models import TvProgress, TvSeason, TvShow

TODAY = datetime.date(2026, 9, 6)

FILM = {
    "title": "Dune: Part Three",
    "overview": "Sand.",
    "release_date": "2026-09-18",
    "status": "Post Production",
    "original_language": "en",
    "budget": 1,
    "runtime": 160,
    "genres": [{"id": 878, "name": "Science Fiction"}],
    "vote_average": 0,
    "vote_count": 0,
    "imdb_id": "",
    "poster_path": "/p.jpg",
    "release_dates": {"results": []},
}

SHOW = {
    "name": "Severance",
    "overview": "",
    "first_air_date": "2022-02-18",
    "status": "Returning Series",
    "episode_run_time": [50],
    "next_episode_to_air": {"season_number": 3, "air_date": "2026-09-18"},
    "seasons": [{"season_number": 3, "air_date": "2026-09-04", "episode_count": 3}],
    "external_ids": {},
}

SEASON = {
    "name": "Season 3",
    "air_date": "2026-09-04",
    "episodes": [{"episode_number": 1, "id": 91, "name": "One", "air_date": "2026-09-18"}],
}


def a_connector():
    connector = Mock()
    connector.get_movie_details.return_value = FILM
    connector.get_tv_details.return_value = SHOW
    connector.get_tv_season_details.return_value = SEASON
    return connector


class WhatIsDueTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        cls.user = User.objects.create_user(username="alice", password="pw")
        cls.movie = Movie.objects.create(
            tmdb_id=1, title="Dune: Part Three", overview="", release_date=TODAY
        )

    def test_a_film_nobody_shelved_is_never_asked_about(self):
        # However stale it is. The catalogue is long and most of it is nobody's.
        self.assertEqual(due_films(10, today=TODAY), [])

    def test_a_film_on_a_watchlist_is_due_the_first_time(self):
        Watchlist.objects.create(user=self.user, movie=self.movie)

        self.assertEqual(due_films(10, today=TODAY), [self.movie])

    def test_a_date_about_to_arrive_is_asked_about_more_often(self):
        Watchlist.objects.create(user=self.user, movie=self.movie)
        far = Movie.objects.create(
            tmdb_id=2, title="Later", overview="", release_date=datetime.date(2030, 1, 1)
        )
        Watchlist.objects.create(user=self.user, movie=far)
        checked = timezone.now() - datetime.timedelta(hours=13)
        Movie.objects.update(calendar_checked_at=checked)

        # Both were checked thirteen hours ago. Only the one whose date is a
        # fortnight out is worth asking about again this soon.
        self.assertEqual(due_films(10, today=TODAY), [self.movie])

    def test_a_film_checked_a_moment_ago_is_left_alone(self):
        Watchlist.objects.create(user=self.user, movie=self.movie)
        Movie.objects.update(calendar_checked_at=timezone.now())

        self.assertEqual(due_films(10, today=TODAY), [])

    def test_a_date_about_to_arrive_outranks_a_title_never_checked(self):
        Watchlist.objects.create(user=self.user, movie=self.movie)
        Movie.objects.update(calendar_checked_at=timezone.now() - NEAR_TTL * 2)
        undated = Movie.objects.create(tmdb_id=3, title="Unasked", overview="")
        Watchlist.objects.create(user=self.user, movie=undated)

        # A run cut short by its limit should have spent it on what was about to
        # be wrong, not on a film with no announced date at all.
        self.assertEqual(due_films(1, today=TODAY), [self.movie])
        self.assertEqual(due_films(2, today=TODAY), [self.movie, undated])

    def test_a_title_in_both_queues_does_not_cost_two_slots(self):
        # Everything near is also far. Dropping the duplicate after the slice
        # rather than before it spent a run's budget on rows it threw away.
        Watchlist.objects.create(user=self.user, movie=self.movie)
        undated = Movie.objects.create(tmdb_id=3, title="Unasked", overview="")
        Watchlist.objects.create(user=self.user, movie=undated)

        self.assertEqual(due_films(2, today=TODAY), [self.movie, undated])

    def test_one_member_can_be_walked_on_their_own(self):
        bob = User.objects.create_user(username="bob", password="pw")
        Watchlist.objects.create(user=bob, movie=self.movie)

        self.assertEqual(due_films(10, user=self.user, today=TODAY), [])
        self.assertEqual(due_films(10, user=bob, today=TODAY), [self.movie])

    def test_a_series_tracked_at_the_season_is_a_series_being_watched(self):
        show = TvShow.objects.create(tmdb_id=9, title="Severance")
        season = TvSeason.objects.create(show=show, season_number=3)
        TvProgress.objects.create(user=self.user, season=season, state=TvProgress.WATCHING)

        self.assertEqual(due_shows(10, today=TODAY), [show])


class WarmingTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        cls.user = User.objects.create_user(username="alice", password="pw")
        cls.movie = Movie.objects.create(
            tmdb_id=1, title="Dune: Part Three", overview="", release_date=TODAY
        )
        Watchlist.objects.create(user=cls.user, movie=cls.movie)

    def test_a_film_nobody_opened_is_refreshed(self):
        connector = a_connector()

        with patch("movies.services.served_countries", return_value={"FR"}):
            read = warm(limit=10, connector=connector, today=TODAY)

        self.assertEqual(read["films"], 1)
        self.assertTrue(connector.get_movie_details.called)

    def test_what_was_asked_about_is_stamped(self):
        with patch("movies.services.served_countries", return_value={"FR"}):
            warm(limit=10, connector=a_connector(), today=TODAY)

        self.movie.refresh_from_db()
        self.assertIsNotNone(self.movie.calendar_checked_at)
        self.assertEqual(due_films(10, today=TODAY), [])

    def test_a_title_tmdb_would_not_answer_for_is_retried_rather_than_written_off(self):
        connector = a_connector()
        connector.get_movie_details.side_effect = ValueError

        read = warm(limit=10, connector=connector, today=TODAY)

        self.assertEqual(read, {"films": 0, "shows": 0, "seasons": 0, "failed": 1})
        self.movie.refresh_from_db()
        self.assertIsNone(self.movie.calendar_checked_at)
        self.assertEqual(due_films(10, today=TODAY), [self.movie])

    def test_a_run_stops_at_its_limit(self):
        for number in range(2, 6):
            other = Movie.objects.create(tmdb_id=number, title=f"Film {number}", overview="")
            Watchlist.objects.create(user=self.user, movie=other)
        connector = a_connector()

        with patch("movies.services.served_countries", return_value={"FR"}):
            read = warm(limit=2, connector=connector, today=TODAY)

        self.assertEqual(read["films"], 2)
        self.assertEqual(connector.get_movie_details.call_count, 2)

    def test_one_connector_serves_the_whole_run(self):
        show = TvShow.objects.create(tmdb_id=9, title="Severance")
        TvProgress.objects.create(user=self.user, show=show, state=TvProgress.WATCHING)

        with (
            patch("movies.services.served_countries", return_value={"FR"}),
            patch("moviebuff.calendar_freshness.TMDbConnector") as built,
        ):
            warm(limit=10, connector=a_connector(), today=TODAY)

        # tmdbsimple keeps its key and its timeouts as module globals that the
        # connector writes on construction, so one per title is churn.
        self.assertFalse(built.called)

    def test_a_series_is_read_and_stamped_without_its_updated_at_moving(self):
        show = TvShow.objects.create(tmdb_id=9, title="Severance")
        TvProgress.objects.create(user=self.user, show=show, state=TvProgress.WATCHING)

        with patch("movies.services.served_countries", return_value={"FR"}):
            read = warm(limit=10, connector=a_connector(), today=TODAY)

        show.refresh_from_db()
        self.assertEqual(read["shows"], 1)
        self.assertEqual(read["seasons"], 1)
        self.assertIsNotNone(show.calendar_checked_at)


class QueueWarmSurvivesABrokerOutageTests(TestCase):
    """A calendar a few hours stale beats a page that will not open."""

    @classmethod
    def setUpTestData(cls):
        cls.user = User.objects.create_user(username="alice", password="pw")
        cache.clear()

    def test_a_broker_that_is_down_costs_a_pass_and_not_the_page(self):
        # Nothing runs on a worker here: without ATOMIC_REQUESTS the callback
        # fires inline, still inside the request, so an unguarded .delay would
        # raise out of a page whose only crime was being opened.
        with patch("moviebuff.tasks.warm_calendar_for.delay", side_effect=OSError("no broker")):
            with self.captureOnCommitCallbacks(execute=True):
                queue_warm(self.user)

    def test_a_pass_that_was_never_queued_is_not_suppressed_for_half_an_hour(self):
        with patch("moviebuff.tasks.warm_calendar_for.delay", side_effect=OSError("no broker")):
            with self.captureOnCommitCallbacks(execute=True):
                queue_warm(self.user)

        with patch("moviebuff.tasks.warm_calendar_for.delay") as queued:
            with self.captureOnCommitCallbacks(execute=True):
                self.assertTrue(queue_warm(self.user))

        queued.assert_called_once()


class NightlyWarmTests(SimpleTestCase):
    """Beat walks every shelf once a night, so no operator timer is needed."""

    def test_the_whole_calendar_is_warmed_on_a_clock(self):
        scheduled = settings.CELERY_BEAT_SCHEDULE["warm-calendar"]

        self.assertEqual(scheduled["task"], tasks.warm_calendar.name)
        self.assertIsInstance(scheduled["schedule"], crontab)
        self.assertEqual(scheduled["kwargs"], {"limit": 200})

    def test_the_nightly_pass_walks_everybody_s_shelves(self):
        with patch("moviebuff.tasks.warm", return_value={"films": 0}) as walked:
            tasks.warm_calendar(limit=200)

        walked.assert_called_once_with(limit=200)
