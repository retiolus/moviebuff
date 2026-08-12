from unittest.mock import patch

import requests
from django.core.cache import cache
from django.test import TestCase
from django.urls import reverse

from movies.services import MAX_ALTERNATIVE_TITLES

# Shaped like a real TMDB search response: two movies, one of them under a title
# translated from its own.
SEARCH_RESULTS = [
    {
        "id": 550,
        "title": "Fight Club",
        "original_title": "Fight Club",
        "release_date": "1999-10-15",
        "poster_path": "/fight.jpg",
    },
    {
        "id": 194,
        "title": "Amélie",
        "original_title": "Le Fabuleux Destin d'Amélie Poulain",
        "release_date": "2001-04-25",
        "poster_path": "/amelie.jpg",
    },
]

# One request per movie, with `credits` and `alternative_titles` folded in, which is
# how TMDB answers `append_to_response`.
DETAILS = {
    550: {
        "title": "Fight Club",
        "original_title": "Fight Club",
        "credits": {
            "crew": [
                {"job": "Writer", "name": "Jim Uhls"},
                {"job": "Director", "name": "David Fincher"},
            ]
        },
        "alternative_titles": {
            "titles": [
                {"iso_3166_1": "US", "title": "Fight Club"},
                {"iso_3166_1": "DE", "title": "Fight Club - Der Club der Kämpfer"},
                {"iso_3166_1": "BR", "title": "Clube da Luta"},
            ]
        },
    },
    194: {
        "title": "Amélie",
        "original_title": "Le Fabuleux Destin d'Amélie Poulain",
        "credits": {"crew": [{"job": "Director", "name": "Jean-Pierre Jeunet"}]},
        "alternative_titles": {"titles": []},
    },
}


class SearchResultsTests(TestCase):
    """A search result carries what it takes to tell two movies of the same name apart."""

    def setUp(self):
        cache.clear()
        self.url = reverse("search_movies")

    def search(self, details=None, side_effect=None):
        with (
            patch("movies.views.TMDbConnector") as search_connector,
            patch("movies.services.TMDbConnector") as details_connector,
        ):
            search_connector.return_value.search_movie.return_value = SEARCH_RESULTS
            lookup = details_connector.return_value.get_movie_details
            if side_effect is not None:
                lookup.side_effect = side_effect
            else:
                lookup.side_effect = lambda tmdb_id, append=None: (details or DETAILS)[
                    tmdb_id
                ]
            response = self.client.get(self.url, {"q": "fight"})
        return response, lookup

    def test_a_result_names_who_directed_the_movie(self):
        response, _ = self.search()

        self.assertContains(response, "Directed by David Fincher")
        self.assertContains(response, "Directed by Jean-Pierre Jeunet")

    def test_a_result_shows_the_original_title_when_it_differs(self):
        response, _ = self.search()

        self.assertContains(
            response, "Original title: Le Fabuleux Destin d&#x27;Amélie Poulain"
        )
        self.assertNotContains(response, "Original title: Fight Club")

    def test_a_result_lists_the_names_the_movie_was_sold_under(self):
        response, _ = self.search()

        self.assertContains(
            response,
            "Alternative titles: Fight Club - Der Club der Kämpfer, Clube da Luta",
        )

    def test_a_name_the_result_already_shows_is_not_repeated(self):
        response, _ = self.search()

        # "Fight Club" is the movie's own title; only the two others are worth printing.
        self.assertNotContains(response, "Alternative titles: Fight Club,")

    def test_a_movie_with_no_other_name_says_nothing(self):
        response, _ = self.search()

        # Amélie has an empty list, so only Fight Club prints the line.
        self.assertContains(response, "Alternative titles:", count=1)

    def test_the_list_of_other_names_is_cut_short(self):
        crowded = {
            550: {
                **DETAILS[550],
                "alternative_titles": {
                    "titles": [{"title": f"Name {i}"} for i in range(30)]
                },
            },
            194: DETAILS[194],
        }

        response, _ = self.search(details=crowded)

        self.assertContains(response, f"Name {MAX_ALTERNATIVE_TITLES - 1}")
        self.assertNotContains(response, f"Name {MAX_ALTERNATIVE_TITLES}")

    def test_a_result_still_lists_when_the_details_are_unreachable(self):
        response, _ = self.search(side_effect=requests.Timeout("too slow"))

        self.assertContains(response, "Fight Club")
        self.assertNotContains(response, "Directed by")
        self.assertNotContains(response, "Alternative titles")

    def test_the_extras_of_a_movie_are_fetched_once_and_remembered(self):
        self.search()
        _, second_lookup = self.search()

        self.assertEqual(second_lookup.call_count, 0)

    def test_a_failed_lookup_is_not_remembered_as_an_answer(self):
        self.search(side_effect=requests.Timeout("too slow"))
        response, lookup = self.search()

        self.assertEqual(lookup.call_count, len(SEARCH_RESULTS))
        self.assertContains(response, "Directed by David Fincher")
