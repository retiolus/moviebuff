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
    def test_episode_groups_come_back_as_the_list_they_carry(self, tmdb):
        tmdb.TV.return_value.episode_groups.return_value = {"results": [{"id": "g"}]}
        connector = TMDbConnector(api_key="k")
        self.assertEqual(connector.get_tv_episode_groups(220542), [{"id": "g"}])
        tmdb.TV.assert_called_once_with(220542)

    @patch("connectors.tmdb_connector.tmdb")
    def test_one_episode_group_is_read_by_its_own_id(self, tmdb):
        connector = TMDbConnector(api_key="k")
        connector.get_tv_episode_group("g")
        tmdb.TV_Episode_Groups.assert_called_once_with("g")
        tmdb.TV_Episode_Groups.return_value.info.assert_called_once_with()

    @patch("connectors.tmdb_connector.tmdb")
    def test_episode_details_pass_the_full_positional_key(self, tmdb):
        connector = TMDbConnector(api_key="k")
        connector.get_tv_episode_details(1399, 1, 2)
        tmdb.TV_Episodes.assert_called_once_with(1399, 1, 2)
        tmdb.TV_Episodes.return_value.info.assert_called_once_with()
