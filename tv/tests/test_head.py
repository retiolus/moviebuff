from unittest.mock import patch

import requests
from django.test import TestCase, override_settings

from tv.models import TvShow

AS2 = "application/activity+json"


@override_settings(
    ACTIVITYPUB_ENABLED=True,
    ACTIVITYPUB_DOMAIN="https://example.com",
    ROOT_URLCONF="moviebuff.urls",
)
class AHeadOnASeriesTests(TestCase):
    """A HEAD on a series' page is answered from the row, never with a TMDB refresh."""

    @classmethod
    def setUpTestData(cls):
        # Held without translations: a GET of this page would read it again from TMDB.
        cls.show = TvShow.objects.create(tmdb_id=1396, title="Breaking Bad")
        cls.url = cls.show.get_absolute_url()

    @patch("tv.services.catalogue.TMDbConnector")
    def test_a_head_on_a_series_calls_no_tmdb(self, connector_cls):
        connector_cls.return_value.get_tv_details.side_effect = requests.ConnectionError

        response = self.client.head(self.url)

        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.content, b"")
        self.assertIn("Accept", response.headers["Vary"])
        connector_cls.assert_not_called()

    @patch("tv.services.catalogue.TMDbConnector")
    def test_activitystreams_still_answers_first(self, connector_cls):
        response = self.client.head(self.url, HTTP_ACCEPT=AS2)

        self.assertEqual(response.status_code, 200)
        self.assertEqual(response["Content-Type"], AS2)
        self.assertIn("Accept", response.headers["Vary"])
        connector_cls.assert_not_called()
