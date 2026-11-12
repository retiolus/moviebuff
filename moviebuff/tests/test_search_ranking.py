"""A title the words plainly name comes first.

TMDB orders by popularity, so a word that is a whole title could come after
films that merely contain it — "amelie" put a film about a mountain fourth.
Only TMDB's first page is reordered, so scrolling never moves a hit from one
screenful to another.
"""

from unittest.mock import patch

from django.contrib.auth import get_user_model
from django.core.cache import cache
from django.test import SimpleTestCase, TestCase
from django.urls import reverse

from moviebuff.catalogue_search import RANKED_WINDOW, rank
from moviebuff.tests.tmdb_answers import by_endpoint
from movies.models import Movie


def movie(tmdb_id, title, original=None, popularity=10.0):
    return {
        "media_type": "movie",
        "id": tmdb_id,
        "title": title,
        "original_title": original or title,
        "popularity": popularity,
    }


class RankTests(SimpleTestCase):
    def ids(self, hits):
        return [hit["id"] for hit in hits]

    def test_a_title_that_is_the_words_goes_first(self):
        hits = [movie(1, "Amelie's Miracle"), movie(2, "Mountain Miracle"), movie(3, "Amélie")]

        self.assertEqual(self.ids(rank(hits, "amelie")), [3, 1, 2])

    def test_a_title_merely_starting_with_the_words_keeps_its_place(self):
        hits = [movie(1, "Finding Nolan"), movie(2, "Nolan's Odyssey")]

        self.assertEqual(self.ids(rank(hits, "nolan")), [1, 2])

    def test_the_original_title_counts_as_a_name(self):
        hits = [movie(1, "Something Else"), movie(2, "Amelie", "Le Fabuleux Destin")]
        ranked = rank(hits, "le fabuleux destin")

        self.assertEqual(self.ids(ranked), [2, 1])

    def test_a_title_held_here_comes_before_one_nobody_opened(self):
        hits = [movie(1, "Dune Drifter"), movie(2, "Dune World")]

        self.assertEqual(self.ids(rank(hits, "space", held={("movie", 2)})), [2, 1])

    def test_an_obscure_title_is_not_raised_over_the_one_everybody_means(self):
        hits = [
            movie(194, "Le Fabuleux Destin d'Amélie Poulain", popularity=40.0),
            movie(7, "Amélie", popularity=0.6),
        ]

        self.assertEqual(self.ids(rank(hits, "amelie")), [194, 7])

    def test_tmdb_s_order_settles_the_rest(self):
        hits = [movie(n, f"Film {n}") for n in range(5)]

        self.assertEqual(self.ids(rank(hits, "unrelated")), [0, 1, 2, 3, 4])

    def test_a_year_at_the_end_does_not_stop_the_title_from_matching(self):
        hits = [movie(1, "Dune Part Two"), movie(2, "Dune")]

        self.assertEqual(self.ids(rank(hits, "dune 2021")), [2, 1])

    def test_nothing_past_the_first_page_is_moved(self):
        hits = [movie(n, f"Film {n}") for n in range(RANKED_WINDOW)]
        hits.append(movie(99, "Exact"))

        self.assertEqual(self.ids(rank(hits, "exact"))[-1], 99)


class SearchRankingTests(TestCase):
    def setUp(self):
        # Only a member's request may reach out (moviebuff.throttle.may_reach_out).
        self.client.force_login(get_user_model().objects.create_user(username="signed_in_reader"))
        cache.clear()
        patcher = patch("moviebuff.catalogue_search.TMDbConnector")
        self.connector = patcher.start().return_value
        self.addCleanup(patcher.stop)
        extras = patch("moviebuff.search._attach_movie_extras")
        extras.start()
        self.addCleanup(extras.stop)

    def test_a_title_in_the_catalogue_here_is_raised(self):
        Movie.objects.create(tmdb_id=2, title="Space Two")
        results = [movie(1, "Space One"), movie(2, "Space Two")]
        self.connector.search_page.side_effect = by_endpoint(results)

        response = self.client.get(reverse("search"), {"q": "galaxy"})
        cards = [card["tmdb_id"] for card in response.context["page_obj"]]

        self.assertEqual(cards, [2, 1])
