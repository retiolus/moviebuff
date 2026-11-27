"""How a film enters the catalogue, what a refresh keeps off a TMDB payload, and TMDB out."""

import datetime
from unittest.mock import Mock, patch

import requests
from django.contrib.auth import get_user_model
from django.test import TestCase
from django.urls import reverse

from movies.models import Movie
from movies.services import refresh_movie

PAYLOAD = {
    "title": "Gladiator",
    "original_title": "Gladiator",
    "overview": "A general becomes a slave.",
    "release_date": "2000-05-05",
    "status": "Released",
    "original_language": "en",
    "budget": 103000000,
    "revenue": 465516248,
    "runtime": 155,
    "vote_average": 8.2,
    "vote_count": 18000,
    "imdb_id": "tt0172495",
    "poster_path": "/poster.jpg",
    "production_countries": [
        {"iso_3166_1": "GB", "name": "United Kingdom"},
        {"iso_3166_1": "US", "name": "United States of America"},
    ],
    "production_companies": [
        {"id": 33, "name": "Universal Pictures"},
        {"id": 1585, "name": "Scott Free Productions"},
        {"id": 694, "name": None},
    ],
    "release_dates": {
        "results": [
            {
                "iso_3166_1": "US",
                "release_dates": [
                    {"type": 3, "release_date": "2000-05-05T00:00:00.000Z"},
                    {"type": 5, "release_date": "2000-11-21T00:00:00.000Z"},
                    {"type": 4, "release_date": "2009-01-06T00:00:00.000Z"},
                ],
            },
            {
                "iso_3166_1": "FR",
                "release_dates": [
                    {"type": 5, "release_date": "2000-10-10T00:00:00.000Z"},
                    {"type": 4, "release_date": "2008-12-01T00:00:00.000Z"},
                ],
            },
            {
                "iso_3166_1": "IT",
                "release_dates": [{"type": 1, "release_date": "2000-05-01T00:00:00.000Z"}],
            },
        ]
    },
}


# What TMDB answers for a film it has only announced: a title, and nulls elsewhere.
ANNOUNCED = {
    "id": 1241132,
    "title": "Johnny English 4",
    "overview": None,
    "release_date": None,
    "poster_path": None,
}


def a_connector(payload=PAYLOAD):
    connector = Mock()
    connector.get_movie_details.return_value = payload
    return connector


class RefreshMovieTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        cls.movie = Movie.objects.create(
            tmdb_id=98, title="Gladiator", overview="", tmdb_poster_path=""
        )

    def test_a_stale_record_is_brought_up_to_date(self):
        refresh_movie(self.movie, connector=a_connector())

        self.movie.refresh_from_db()
        self.assertEqual(self.movie.overview, "A general becomes a slave.")
        self.assertEqual(self.movie.imdb_id, "tt0172495")

    def test_the_record_keeps_what_tmdb_says_the_film_is(self):
        refresh_movie(self.movie, connector=a_connector())

        self.movie.refresh_from_db()
        self.assertEqual(self.movie.status, "Released")
        self.assertEqual(self.movie.revenue, 465516248)
        self.assertEqual(self.movie.original_title, "Gladiator")
        self.assertEqual(
            self.movie.production_countries,
            [
                {"code": "GB", "name": "United Kingdom"},
                {"code": "US", "name": "United States of America"},
            ],
        )
        # A company TMDB lists without a name is not a studio anyone can read.
        self.assertEqual(self.movie.studios, ["Universal Pictures", "Scott Free Productions"])

    def test_the_home_releases_and_the_first_showing_are_the_earliest_anywhere(self):
        # France pressed the disc and streamed it first; the page does not know its reader's
        # country.
        refresh_movie(self.movie, connector=a_connector())

        self.movie.refresh_from_db()
        self.assertEqual(self.movie.physical_release_date, datetime.date(2000, 10, 10))
        self.assertEqual(self.movie.digital_release_date, datetime.date(2008, 12, 1))
        self.assertEqual(self.movie.first_shown_date, datetime.date(2000, 5, 1))

    def test_a_film_with_no_home_release_keeps_none(self):
        connector = a_connector({**PAYLOAD, "release_dates": {"results": []}})

        refresh_movie(self.movie, connector=connector)

        self.movie.refresh_from_db()
        self.assertIsNone(self.movie.digital_release_date)
        self.assertIsNone(self.movie.physical_release_date)
        self.assertIsNone(self.movie.first_shown_date)

    def test_a_film_read_today_is_not_read_again_for_what_tmdb_has_not_got(self):
        # Most films have no budget on TMDB: asking at every visit would not give them one.
        connector = a_connector({**PAYLOAD, "budget": 0, "imdb_id": None, "runtime": None})

        refresh_movie(self.movie, connector=connector)
        refresh_movie(Movie.objects.get(pk=self.movie.pk), connector=connector)

        connector.get_movie_details.assert_called_once()

    def test_tmdb_being_unreachable_leaves_the_row_alone(self):
        connector = a_connector()
        connector.get_movie_details.side_effect = requests.Timeout

        # The page renders what is known rather than failing on a third party that did not answer.
        self.assertEqual(refresh_movie(self.movie, connector=connector), self.movie)
        self.movie.refresh_from_db()
        self.assertEqual(self.movie.overview, "")

    def test_a_film_tmdb_has_no_poster_for_keeps_an_empty_path(self):
        # An announced film has no artwork yet, and TMDB says so with a null.
        connector = a_connector({**PAYLOAD, "poster_path": None, "overview": None})

        refresh_movie(self.movie, connector=connector)

        self.movie.refresh_from_db()
        self.assertEqual(self.movie.tmdb_poster_path, "")

    @patch("movies.services.TMDbConnector")
    def test_a_film_without_a_poster_still_has_a_page(self, connector_cls):
        connector_cls.return_value = a_connector({**PAYLOAD, "poster_path": None})

        response = self.client.get(reverse("movie_details", args=[self.movie.id]))

        self.assertEqual(response.status_code, 200)

    def test_a_movie_without_a_tmdb_id_is_never_fetched_for(self):
        connector = a_connector()
        orphan = Movie.objects.create(
            tmdb_id=None, title="Home video", overview="", tmdb_poster_path=""
        )

        refresh_movie(orphan, connector=connector)

        connector.get_movie_details.assert_not_called()

    @patch("movies.services.TMDbConnector")
    def test_what_was_kept_reaches_the_page(self, connector_cls):
        connector_cls.return_value = a_connector()
        self.client.force_login(get_user_model().objects.create_user(username="alice"))

        response = self.client.get(reverse("movie_details", args=[self.movie.id]))

        self.assertContains(response, "media-facts")
        self.assertContains(response, "$465,516,248")
        self.assertContains(response, "Universal Pictures")


class FirstVisitTests(TestCase):
    def setUp(self):
        # Only a member's request may reach out (moviebuff.throttle.may_reach_out).
        self.client.force_login(get_user_model().objects.create_user(username="signed_in_reader"))

    @patch("movies.services.TMDbConnector")
    def test_an_announced_film_is_catalogued_and_opened(self, connector_cls):
        connector_cls.return_value = a_connector(ANNOUNCED)

        response = self.client.get(reverse("handle_movie_redirect", args=[1241132]))

        movie = Movie.objects.get(tmdb_id=1241132)
        self.assertRedirects(
            response,
            reverse("movie_details", args=[movie.id]),
            fetch_redirect_response=False,
        )
        self.assertEqual(movie.title, "Johnny English 4")
        self.assertEqual(movie.overview, "")
        self.assertEqual(movie.tmdb_poster_path, "")
        self.assertIsNone(movie.release_date)

    @patch("movies.services.TMDbConnector")
    def test_a_film_already_known_is_opened_without_asking_tmdb(self, connector_cls):
        connector_cls.return_value = a_connector()
        movie = Movie.objects.create(
            tmdb_id=98, title="Gladiator", overview="", tmdb_poster_path=""
        )

        response = self.client.get(reverse("handle_movie_redirect", args=[98]))

        self.assertRedirects(
            response,
            reverse("movie_details", args=[movie.id]),
            fetch_redirect_response=False,
        )
        connector_cls.return_value.get_movie_details.assert_not_called()

    @patch("movies.services.TMDbConnector")
    def test_tmdb_being_unreachable_is_a_missing_page_not_a_crash(self, connector_cls):
        connector = a_connector()
        connector.get_movie_details.side_effect = requests.Timeout
        connector_cls.return_value = connector

        response = self.client.get(reverse("handle_movie_redirect", args=[1241132]))

        self.assertEqual(response.status_code, 404)
        self.assertFalse(Movie.objects.filter(tmdb_id=1241132).exists())
