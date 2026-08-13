"""What a refresh keeps off a TMDB payload, and what it does when TMDB is out."""

import datetime
from unittest.mock import Mock, patch

import requests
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
        ]
    },
}


def a_connector(payload=PAYLOAD):
    connector = Mock()
    connector.get_movie_details.return_value = payload
    return connector


class RefreshMovieTests(TestCase):
    def setUp(self):
        self.movie = Movie.objects.create(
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
        self.assertEqual(
            self.movie.studios, ["Universal Pictures", "Scott Free Productions"]
        )

    def test_the_home_releases_are_the_earliest_of_their_kind_anywhere(self):
        # France pressed the disc first and streamed it first; the page has no
        # idea which country its reader is in, so it says when it happened at all.
        refresh_movie(self.movie, connector=a_connector())

        self.movie.refresh_from_db()
        self.assertEqual(self.movie.physical_release_date, datetime.date(2000, 10, 10))
        self.assertEqual(self.movie.digital_release_date, datetime.date(2008, 12, 1))

    def test_a_film_with_no_home_release_keeps_none(self):
        connector = a_connector({**PAYLOAD, "release_dates": {"results": []}})

        refresh_movie(self.movie, connector=connector)

        self.movie.refresh_from_db()
        self.assertIsNone(self.movie.digital_release_date)
        self.assertIsNone(self.movie.physical_release_date)

    def test_tmdb_being_unreachable_leaves_the_row_alone(self):
        connector = a_connector()
        connector.get_movie_details.side_effect = requests.Timeout

        # The page renders what is already known rather than failing on a third
        # party that did not answer in time.
        self.assertEqual(refresh_movie(self.movie, connector=connector), self.movie)
        self.movie.refresh_from_db()
        self.assertEqual(self.movie.overview, "")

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

        response = self.client.get(reverse("movie_details", args=[self.movie.id]))

        self.assertContains(response, "media-facts")
        self.assertContains(response, "$465,516,248")
        self.assertContains(response, "Universal Pictures")
