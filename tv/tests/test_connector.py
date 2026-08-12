"""The TMDB TV endpoints are thin wrappers; check they call through as asked."""

from unittest.mock import patch

from django.test import SimpleTestCase

from connectors.tmdb_connector import TMDbConnector


class TmdbTvConnectorTests(SimpleTestCase):
    @patch("connectors.tmdb_connector.tmdb")
    def test_search_tv_returns_the_results_list(self, tmdb):
        tmdb.Search.return_value.results = [{"id": 1399}]
        connector = TMDbConnector(api_key="k")
        self.assertEqual(connector.search_tv("thrones"), [{"id": 1399}])
        tmdb.Search.return_value.tv.assert_called_once_with(query="thrones")

    @patch("connectors.tmdb_connector.tmdb")
    def test_show_details_forward_the_append_sections(self, tmdb):
        connector = TMDbConnector(api_key="k")
        connector.get_tv_details(1399, append="external_ids")
        tmdb.TV.assert_called_once_with(1399)
        tmdb.TV.return_value.info.assert_called_once_with(append_to_response="external_ids")

    @patch("connectors.tmdb_connector.tmdb")
    def test_episode_details_pass_the_full_positional_key(self, tmdb):
        connector = TMDbConnector(api_key="k")
        connector.get_tv_episode_details(1399, 1, 2)
        tmdb.TV_Episodes.assert_called_once_with(1399, 1, 2)
        tmdb.TV_Episodes.return_value.info.assert_called_once_with()

    @patch("connectors.tmdb_connector.tmdb")
    def test_episode_external_ids_reach_the_bridge_endpoint(self, tmdb):
        connector = TMDbConnector(api_key="k")
        connector.get_tv_episode_external_ids(1399, 1, 2)
        tmdb.TV_Episodes.return_value.external_ids.assert_called_once_with()
