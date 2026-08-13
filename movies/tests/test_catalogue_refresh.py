"""What a refresh keeps off a TMDB payload, and what it does when TMDB is out."""

from unittest.mock import Mock

import requests
from django.test import TestCase

from movies.models import Movie
from movies.services import refresh_movie

PAYLOAD = {
    "title": "Gladiator",
    "overview": "A general becomes a slave.",
    "release_date": "2000-05-05",
    "original_language": "en",
    "budget": 103000000,
    "runtime": 155,
    "vote_average": 8.2,
    "vote_count": 18000,
    "imdb_id": "tt0172495",
    "poster_path": "/poster.jpg",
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
