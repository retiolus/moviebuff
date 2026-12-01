"""Which titles TMDB says are sexual content, kept so a guest's front page leaves them out."""

from io import StringIO
from unittest.mock import Mock, patch

import requests
from django.core.management import call_command
from django.test import SimpleTestCase, TestCase
from django.utils import timezone

from moviebuff.facts import tmdb_adult
from movies.models import Movie, Watched
from movies.services import refresh_movie
from notifications.tests.harness import a_member
from tv.models import TvSeason, TvShow, TvWatch
from tv.services.catalogue import ensure_show

NOW = timezone.now()
ECCHI = {"keywords": {"results": [{"id": 1, "name": "Ecchi"}]}}


class ReadingTheAnswerTests(SimpleTestCase):
    def test_what_an_answer_says(self):
        for payload, expected in (
            ({"adult": True}, True),
            ({"adult": False}, False),
            ({"adult": False, "keywords": {"keywords": [{"name": "softcore"}]}}, True),
            (ECCHI, True),
            ({"keywords": {"keywords": [{"name": "heist"}]}}, False),
            ({"keywords": {"results": []}}, False),
            ({"title": "Nothing said"}, None),
        ):
            with self.subTest(payload=payload):
                self.assertIs(tmdb_adult(payload), expected)


class KeptFromTmdbTests(TestCase):
    def test_a_film_keeps_what_its_keywords_say(self):
        movie = Movie.objects.create(tmdb_id=1, title="", overview="", tmdb_poster_path="")
        connector = Mock()
        connector.get_movie_details.return_value = {
            "title": "Film",
            "adult": False,
            "keywords": {"keywords": [{"name": "erotica"}]},
        }

        refresh_movie(movie, connector=connector)

        self.assertIs(Movie.objects.get(pk=movie.pk).adult, True)
        self.assertIn("keywords", connector.get_movie_details.call_args.kwargs["append"])

    def test_a_series_keeps_what_its_keywords_say(self):
        connector = Mock()
        connector.get_tv_details.return_value = {"name": "Show", "seasons": [], **ECCHI}

        self.assertIs(ensure_show(7, connector=connector).adult, True)

    def test_an_answer_that_says_nothing_leaves_the_title_unasked(self):
        connector = Mock()
        connector.get_tv_details.return_value = {"name": "Show", "seasons": []}

        self.assertIsNone(ensure_show(7, connector=connector).adult)


class BackfillTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        cls.member = a_member("alice")

    def run_command(self, connector, **opts):
        with patch(
            "moviebuff.management.commands.backfill_adult.TMDbConnector",
            return_value=connector,
        ):
            call_command("backfill_adult", stdout=StringIO(), stderr=StringIO(), **opts)

    def a_connector(self):
        connector = Mock()
        connector.get_movie_details.return_value = {"adult": False, "keywords": {"keywords": []}}
        connector.get_tv_details.return_value = ECCHI
        return connector

    def a_rated_film(self, tmdb_id, **fields):
        movie = Movie.objects.create(
            tmdb_id=tmdb_id, title=f"Film {tmdb_id}", overview="", tmdb_poster_path="", **fields
        )
        Watched.objects.create(watched_date=NOW, user=self.member, movie=movie, rating=4.0)
        return movie

    def test_a_rated_film_and_a_series_rated_by_season_are_asked_about(self):
        movie = self.a_rated_film(1)
        show = TvShow.objects.create(tmdb_id=2, title="Show")
        season = TvSeason.objects.create(show=show, season_number=1)
        TvWatch.objects.create(watched_date=NOW, user=self.member, season=season, rating=3.0)

        self.run_command(self.a_connector())

        self.assertIs(Movie.objects.get(pk=movie.pk).adult, False)
        self.assertIs(TvShow.objects.get(pk=show.pk).adult, True)

    def test_a_title_nobody_rated_or_already_asked_about_is_left_alone(self):
        Movie.objects.create(tmdb_id=1, title="Unrated", overview="", tmdb_poster_path="")
        self.a_rated_film(2, adult=False)
        connector = self.a_connector()

        self.run_command(connector)

        connector.get_movie_details.assert_not_called()

    def test_a_title_tmdb_will_not_answer_for_is_left_for_the_next_run(self):
        movie = self.a_rated_film(1)
        connector = self.a_connector()
        connector.get_movie_details.side_effect = requests.RequestException("down")

        self.run_command(connector)

        self.assertIsNone(Movie.objects.get(pk=movie.pk).adult)

    def test_a_limit_stops_the_walk_where_it_says(self):
        for tmdb_id in range(1, 4):
            self.a_rated_film(tmdb_id)

        self.run_command(self.a_connector(), limit=2)

        self.assertEqual(Movie.objects.exclude(adult=None).count(), 2)

    def test_a_limit_counts_the_questions_whatever_the_answers(self):
        for tmdb_id in range(1, 4):
            self.a_rated_film(tmdb_id)
        connector = self.a_connector()
        connector.get_movie_details.return_value = {}

        self.run_command(connector, limit=2)

        self.assertEqual(connector.get_movie_details.call_count, 2)
        connector.get_tv_details.assert_not_called()
