"""The TMDB TV endpoints are thin wrappers; check they call through as asked."""

from unittest.mock import patch

from django.test import SimpleTestCase

from connectors.tmdb_connector import TMDbConnector


class TmdbTvConnectorTests(SimpleTestCase):
    @patch("connectors.tmdb_connector.tmdb")
    def test_search_tv_returns_the_results_list(self, tmdb):
        tmdb.Search.return_value.tv.return_value = {"results": [{"id": 1399}], "total_results": 1}
        connector = TMDbConnector(api_key="k")
        self.assertEqual(connector.search_tv("thrones"), [{"id": 1399}])
        tmdb.Search.return_value.tv.assert_called_once_with(query="thrones", include_adult=True)

    @patch("connectors.tmdb_connector.tmdb")
    def test_every_search_asks_for_adult_titles_and_drops_them_unless_kept(self, tmdb):
        # TMDB hides some titles that are not adult unless asked to include adult ones.
        found = [{"id": 1, "adult": False}, {"id": 2, "adult": True}, {"id": 3}]
        for call in ("movie", "tv"):
            getattr(tmdb.Search.return_value, call).return_value = {
                "results": found,
                "total_results": 3,
                "total_pages": 1,
            }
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
    def test_a_search_finding_nothing_is_asked_again_without_accents_or_punctuation(self, tmdb):
        # TMDB finds some exact titles only once stripped this way.
        connector = TMDbConnector(api_key="k")
        cases = [
            ("The Happiest Day of Olli Mäki", "The Happiest Day of Olli Maki"),
            ("Jeanne Dielman, 23, quai du Commerce", "Jeanne Dielman 23 quai du Commerce"),
            ("Nắng", "Nang"),
            ("Olli Ma\u0308ki", "Olli Maki"),
            ("ﬁlm™", "film"),
            ("機動戦士ガンダム", None),
            ("हिन्दी मीडियम", None),
            ("Heat ", None),
        ]
        for read, call in (
            (lambda query: connector.search_movie(query, year=2016), "movie"),
            (lambda query: connector.search_tv(query), "tv"),
            (lambda query: connector.search_page("movie", query)["results"], "movie"),
        ):
            for query, plain in cases:
                with self.subTest(call=call, query=query):
                    endpoint = getattr(tmdb.Search.return_value, call)
                    endpoint.reset_mock()
                    endpoint.side_effect = lambda query, missed=query, **_: (
                        {"results": [], "total_results": 0, "total_pages": 0}
                        if query == missed
                        else {"results": [{"id": 1}], "total_results": 1, "total_pages": 1}
                    )

                    found = read(query)

                    asked = [kwargs.pop("query") for _, kwargs in endpoint.call_args_list]
                    self.assertEqual(asked, [query, plain] if plain else [query])
                    self.assertEqual(found, [{"id": 1}] if plain else [])
                    first, *again = [kwargs for _, kwargs in endpoint.call_args_list]
                    self.assertEqual(again, [first] if plain else [])

        with self.subTest("found at once"):
            endpoint = tmdb.Search.return_value.movie
            endpoint.reset_mock()
            endpoint.side_effect = None
            endpoint.return_value = {"results": [{"id": 2}], "total_results": 1}

            self.assertEqual(connector.search_movie("Démons"), [{"id": 2}])
            endpoint.assert_called_once_with(query="Démons", include_adult=True)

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
