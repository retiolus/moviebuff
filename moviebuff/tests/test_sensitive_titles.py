"""The kinds of sensitive title TMDB files titles under, as kept from its answers."""

from io import StringIO
from unittest.mock import Mock, patch

import requests
from django.core.management import call_command
from django.test import SimpleTestCase, TestCase
from django.utils import timezone

from moviebuff.sensitive import categories_in
from movies.models import Movie
from movies.services import refresh_movie
from tv.models import TvShow
from tv.services.catalogue import ensure_show

NOW = timezone.now()
ECCHI = {"keywords": {"results": [{"id": 1, "name": "Ecchi"}]}}
PORN, EROTICA = ["pornography"], ["erotica"]


class ReadingTheAnswerTests(SimpleTestCase):
    def test_what_an_answer_says(self):
        for payload, kinds in (
            ({"adult": True}, PORN),
            ({"adult": False}, None),
            ({"adult": True, "keywords": {"keywords": [{"name": "softcore"}]}}, PORN + EROTICA),
            ({"adult": False, "keywords": {"keywords": [{"name": "Hentai"}]}}, ["hentai"]),
            (ECCHI, ["ecchi"]),
            ({"keywords": {"keywords": [{"name": "heist"}]}}, []),
            ({"title": "Nothing said"}, None),
        ):
            with self.subTest(payload=payload):
                self.assertEqual(categories_in(payload), kinds)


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

        movie.refresh_from_db()
        self.assertEqual(movie.sensitive_categories, EROTICA)
        self.assertIn("keywords", connector.get_movie_details.call_args.kwargs["append"])

    def test_a_series_keeps_what_its_keywords_say(self):
        connector = Mock()
        connector.get_tv_details.return_value = {"name": "Show", "seasons": [], **ECCHI}

        self.assertEqual(ensure_show(7, connector=connector).sensitive_categories, ["ecchi"])

    def test_an_answer_that_says_nothing_leaves_the_title_unasked(self):
        connector = Mock()
        connector.get_tv_details.return_value = {"name": "Show", "seasons": []}

        self.assertIsNone(ensure_show(7, connector=connector).sensitive_categories)


class BackfillTests(TestCase):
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

    def a_title(self, tmdb_id, **fields):
        return Movie.objects.create(
            tmdb_id=tmdb_id, title=f"Film {tmdb_id}", overview="", tmdb_poster_path="", **fields
        )

    def test_every_title_not_yet_asked_about_is_asked(self):
        movie = self.a_title(1)
        show = TvShow.objects.create(tmdb_id=2, title="Show")
        known = self.a_title(3, sensitive_categories=[])
        connector = self.a_connector()

        self.run_command(connector)

        movie.refresh_from_db()
        show.refresh_from_db()
        self.assertEqual((movie.sensitive_categories, show.sensitive_categories), ([], ["ecchi"]))
        asked = [call.args[0] for call in connector.get_movie_details.call_args_list]
        self.assertNotIn(known.tmdb_id, asked)

    def test_a_title_tmdb_will_not_answer_for_is_left_for_the_next_run(self):
        movie = self.a_title(1)
        connector = self.a_connector()
        connector.get_movie_details.side_effect = requests.RequestException("down")

        self.run_command(connector)

        self.assertIsNone(Movie.objects.get(pk=movie.pk).sensitive_categories)

    def test_a_limit_counts_the_questions_whatever_the_answers(self):
        for tmdb_id in range(1, 4):
            self.a_title(tmdb_id)
        connector = self.a_connector()
        connector.get_movie_details.return_value = {}

        self.run_command(connector, limit=2)

        self.assertEqual(connector.get_movie_details.call_count, 2)
        connector.get_tv_details.assert_not_called()
