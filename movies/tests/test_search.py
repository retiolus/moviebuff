from unittest.mock import patch

import requests
from django.core.cache import cache
from django.test import TestCase
from django.urls import reverse

# Shaped like a real TMDB search response: two films, one of them under a title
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

CREDITS = {
    550: {
        "crew": [
            {"job": "Writer", "name": "Jim Uhls"},
            {"job": "Director", "name": "David Fincher"},
        ]
    },
    194: {"crew": [{"job": "Director", "name": "Jean-Pierre Jeunet"}]},
}


class SearchResultsTests(TestCase):
    """A search result carries what it takes to tell two films of the same name apart."""

    def setUp(self):
        cache.clear()
        self.url = reverse("search_movies")

    def search(self, credits=None, side_effect=None):
        with (
            patch("movies.views.TMDbConnector") as search_connector,
            patch("movies.services.TMDbConnector") as credits_connector,
        ):
            search_connector.return_value.search_movie.return_value = SEARCH_RESULTS
            lookup = credits_connector.return_value.get_movie_credits
            if side_effect is not None:
                lookup.side_effect = side_effect
            else:
                lookup.side_effect = lambda tmdb_id: (credits or CREDITS)[tmdb_id]
            response = self.client.get(self.url, {"q": "fight"})
        return response, lookup

    def test_a_result_names_who_directed_the_film(self):
        response, _ = self.search()

        self.assertContains(response, "Directed by David Fincher")
        self.assertContains(response, "Directed by Jean-Pierre Jeunet")

    def test_a_result_shows_the_original_title_when_it_differs(self):
        response, _ = self.search()

        self.assertContains(
            response, "Original title: Le Fabuleux Destin d&#x27;Amélie Poulain"
        )
        self.assertNotContains(response, "Original title: Fight Club")

    def test_a_result_still_lists_when_the_credits_are_unreachable(self):
        response, _ = self.search(side_effect=requests.Timeout("too slow"))

        self.assertContains(response, "Fight Club")
        self.assertNotContains(response, "Directed by")

    def test_the_directors_of_a_film_are_fetched_once_and_remembered(self):
        self.search()
        _, second_lookup = self.search()

        self.assertEqual(second_lookup.call_count, 0)

    def test_a_failed_lookup_is_not_remembered_as_an_answer(self):
        self.search(side_effect=requests.Timeout("too slow"))
        response, lookup = self.search()

        self.assertEqual(lookup.call_count, len(SEARCH_RESULTS))
        self.assertContains(response, "Directed by David Fincher")
