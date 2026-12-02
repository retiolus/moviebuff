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
        tmdb.Search.return_value.tv.assert_called_once_with(query="thrones", include_adult=True)

    @patch("connectors.tmdb_connector.tmdb")
    def test_every_search_asks_for_adult_titles_and_drops_them_unless_kept(self, tmdb):
        # TMDB hides some titles that are not adult unless asked to include adult ones.
        found = [{"id": 1, "adult": False}, {"id": 2, "adult": True}, {"id": 3}]
        tmdb.Search.return_value.results = found
        tmdb.Search.return_value.movie.return_value = {"results": found, "total_pages": 1}
        connector = TMDbConnector(api_key="k")
        for read, call, kept in (
            (lambda: connector.search_movie("antiporno", year=2017), "movie", [1, 3]),
            (lambda: connector.search_tv("white lily"), "tv", [1, 3]),
            (lambda: connector.search_tv("white lily", adult=True), "tv", [1, 2, 3]),
            # Cached for every reader: the search drops them for whoever does not see them.
            (lambda: connector.search_page("movie", "white lily")["results"], "movie", [1, 2, 3]),
        ):
            with self.subTest(call=call, kept=kept):
                tmdb.Search.return_value.reset_mock()
                self.assertEqual([hit["id"] for hit in read()], kept)
                asked = getattr(tmdb.Search.return_value, call).call_args.kwargs
                self.assertIs(asked["include_adult"], True)

    @patch("connectors.tmdb_connector.tmdb")
    def test_a_search_for_people_does_not_ask_for_adult_ones(self, tmdb):
        tmdb.Search.return_value.person.return_value = {"results": [{"id": 1, "adult": True}]}

        answer = TMDbConnector(api_key="k").search_page("person", "riley")

        self.assertEqual(answer["results"], [])
        self.assertNotIn("include_adult", tmdb.Search.return_value.person.call_args.kwargs)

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
