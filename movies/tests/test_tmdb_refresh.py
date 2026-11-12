from unittest.mock import patch

from django.contrib.auth import get_user_model
from django.test import TestCase
from django.urls import reverse

from movies.models import Movie

# Shaped like a real TMDB response: the date is a string and the average a float.
TMDB_PAYLOAD = {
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


class MovieDetailsTmdbRefreshTests(TestCase):
    """A visit that refreshes TMDB data must render it with the model's types."""

    @classmethod
    def setUpTestData(cls):
        # An empty overview marks the record as incomplete, which is what sends
        # the view down the TMDB refresh path.
        cls.movie = Movie.objects.create(
            tmdb_id=9323,
            title="Ghost in the Shell",
            overview="",
            release_date="1995-11-18",
            tmdb_poster_path="",
        )

    def setUp(self):
        # Only a member's request may reach out (moviebuff.throttle.may_reach_out).
        self.client.force_login(get_user_model().objects.create_user(username="signed_in_reader"))

    @patch("movies.services.TMDbConnector")
    def test_release_year_is_rendered_on_the_refreshing_request(self, connector_cls):
        connector_cls.return_value.get_movie_details.return_value = TMDB_PAYLOAD

        response = self.client.get(reverse("movie_details", args=[self.movie.id]))

        self.assertContains(response, "(1995)")

    @patch("movies.services.TMDbConnector")
    def test_vote_average_keeps_its_precision_and_shows_one_decimal(self, connector_cls):
        connector_cls.return_value.get_movie_details.return_value = TMDB_PAYLOAD

        response = self.client.get(reverse("movie_details", args=[self.movie.id]))

        # The TMDB score reads as a badge now; the one-decimal rounding is the point.
        self.assertContains(response, "rating-badge--tmdb")
        self.assertContains(response, ">7.9</span>")
        self.movie.refresh_from_db()
        self.assertEqual(self.movie.tmdb_vote_average, 7.925)

    @patch("movies.services.TMDbConnector")
    def test_unknown_release_date_renders_without_empty_parentheses(self, connector_cls):
        connector_cls.return_value.get_movie_details.return_value = {
            **TMDB_PAYLOAD,
            "title": "Unreleased",
            "release_date": "",
        }
        movie = Movie.objects.create(
            tmdb_id=1234,
            title="Unreleased",
            overview="",
            release_date=None,
            tmdb_poster_path="",
        )

        response = self.client.get(reverse("movie_details", args=[movie.id]))

        self.assertIsNone(Movie.objects.get(pk=movie.pk).release_date)
        self.assertContains(response, 'alt="Poster of Unreleased"')
        self.assertNotContains(response, "()</span>")

    @patch("movies.services.TMDbConnector")
    def test_complete_record_without_last_updated_still_renders(self, connector_cls):
        connector_cls.return_value.get_movie_details.return_value = TMDB_PAYLOAD
        # Every field is populated except the freshness stamp, so the staleness
        # comparison is the only thing left to decide whether to refresh. The
        # record ``setUp`` left incomplete is filled in rather than catalogued a
        # second time under the same TMDB id, which now names one row.
        Movie.objects.filter(pk=self.movie.pk).update(
            overview="Complete",
            original_language="ja",
            budget="10000000",
            runtime="83",
            tmdb_vote_average=7.925,
            tmdb_vote_count=4321,
            imdb_id="tt0113568",
            tmdb_poster_path="/poster.jpg",
            last_updated=None,
        )

        response = self.client.get(reverse("movie_details", args=[self.movie.id]))

        self.assertEqual(response.status_code, 200)
