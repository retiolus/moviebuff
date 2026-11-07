from datetime import date
from unittest.mock import patch

from django.test import TestCase

from fedi.services.movies import ensure_movie_from_note

# A movie this instance has never seen, as TMDB describes it.
TMDB_PAYLOAD = {
    "id": 9323,
    "title": "Ghost in the Shell",
    "overview": "In the year 2029, the barriers of our world have been broken down.",
    "release_date": "1995-11-18",
    "original_language": "ja",
    "budget": 10000000,
    "runtime": 83,
    "vote_average": 7.925,
    "vote_count": 4321,
    "imdb_id": "tt0113568",
    "poster_path": "/poster.jpg",
}

NOTE = {"movie": {"tmdb_id": 9323}}


class EnsureMovieFromNoteTests(TestCase):
    """A movie discovered through federation must carry TMDB's own metadata."""

    @patch("fedi.services.movies.TMDbConnector")
    def test_release_date_comes_from_tmdb_rather_than_today(self, connector_cls):
        connector_cls.return_value.get_movie_details.return_value = TMDB_PAYLOAD

        movie = ensure_movie_from_note(NOTE, allow_fetch=True)

        self.assertEqual(movie.release_date, date(1995, 11, 18))

    @patch("fedi.services.movies.TMDbConnector")
    def test_release_date_stays_unknown_when_tmdb_has_none(self, connector_cls):
        connector_cls.return_value.get_movie_details.return_value = {
            **TMDB_PAYLOAD,
            "release_date": "",
        }

        movie = ensure_movie_from_note(NOTE, allow_fetch=True)

        self.assertIsNone(movie.release_date)
