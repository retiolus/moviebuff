from unittest.mock import patch

import requests
from django.test import TestCase, override_settings
from django.urls import reverse

from movies.models import Movie

AS2 = "application/activity+json"


@override_settings(
    ACTIVITYPUB_ENABLED=True,
    ACTIVITYPUB_DOMAIN="https://example.com",
    ROOT_URLCONF="moviebuff.urls",
)
class AHeadOnAFilmTests(TestCase):
    """A HEAD on a film's page is answered from the row, never with a TMDB refresh."""

    @classmethod
    def setUpTestData(cls):
        # An empty overview is what sends a GET of this page to TMDB.
        cls.movie = Movie.objects.create(tmdb_id=9323, title="Ghost in the Shell", overview="")
        cls.url = reverse("movie_details", args=[cls.movie.id])

    @patch("movies.services.TMDbConnector")
    def test_a_head_on_a_film_calls_no_tmdb(self, connector_cls):
        connector_cls.return_value.get_movie_details.side_effect = requests.ConnectionError

        response = self.client.head(self.url)

        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.content, b"")
        self.assertIn("Accept", response.headers["Vary"])
        connector_cls.assert_not_called()

    @patch("movies.services.TMDbConnector")
    def test_activitystreams_still_answers_first(self, connector_cls):
        response = self.client.head(self.url, HTTP_ACCEPT=AS2)

        self.assertEqual(response.status_code, 200)
        self.assertEqual(response["Content-Type"], AS2)
        self.assertIn("Accept", response.headers["Vary"])
        connector_cls.assert_not_called()
