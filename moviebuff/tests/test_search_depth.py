"""A search is read as far as the reader scrolls, and asked of TMDB once.

It stopped at TMDB's first page — twenty hits — and asked for that page again
at every screenful, spending the reader's budget and the shared key on an
answer it already had.
"""

from unittest.mock import patch

from django.contrib.auth import get_user_model
from django.core.cache import cache
from django.test import SimpleTestCase, TestCase
from django.urls import reverse

from moviebuff.catalogue_search import MAX_TMDB_PAGES, find
from moviebuff.search import SEARCH_RATELIMIT


def hits(page, per_page=20):
    first = (page - 1) * per_page
    return [
        {"media_type": "movie", "id": first + n, "title": f"Dune {first + n}"}
        for n in range(1, per_page + 1)
    ]


class SearchDepthTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        cls.url = reverse("search")

    def setUp(self):
        # Only a member's request may reach out (moviebuff.throttle.may_reach_out).
        self.client.force_login(get_user_model().objects.create_user(username="signed_in_reader"))
        patcher = patch("moviebuff.catalogue_search.TMDbConnector")
        self.connector = patcher.start().return_value
        self.addCleanup(patcher.stop)
        # Directors and other titles are asked elsewhere, and are beside the point.
        extras = patch("moviebuff.search._attach_movie_extras")
        extras.start()
        self.addCleanup(extras.stop)
        self.total_pages = 8
        self.connector.search_page.side_effect = self.answer

    def answer(self, endpoint, query, page=1, year=None, language=None):
        # Films only: the depth is the subject here, and one kind reads it plainly.
        if endpoint != "movie":
            return {"results": [], "total_pages": 0, "total_results": 0}
        return {
            "results": hits(page),
            "total_pages": self.total_pages,
            "total_results": self.total_pages * 20,
        }

    def pages_asked(self):
        return [
            call.kwargs["page"]
            for call in self.connector.search_page.call_args_list
            if call.args[0] == "movie"
        ]

    def get(self, page=None, q="dune"):
        params = {"q": q}
        if page:
            params["page"] = page
        return self.client.get(self.url, params)

    def test_a_screenful_past_the_first_twenty_is_found(self):
        response = self.get(page=3)

        self.assertContains(response, "Dune 21")
        self.assertEqual(self.pages_asked(), [1, 2])

    def test_scrolling_on_asks_tmdb_only_for_what_it_has_not_sent(self):
        self.get()
        self.get(page=2)
        self.get(page=3)

        self.assertEqual(self.pages_asked(), [1, 2])

    def test_the_same_search_is_asked_of_tmdb_once(self):
        self.get()
        self.client.logout()
        self.get()

        self.assertEqual(self.pages_asked(), [1])

    def test_the_same_words_spelled_differently_are_one_search(self):
        self.get(q="Dune")
        self.get(q="  dune ")

        self.assertEqual(self.pages_asked(), [1])

    def test_a_page_already_held_is_read_after_the_budget_is_spent(self):
        self.get()
        for word in range(SEARCH_RATELIMIT):
            self.get(q=f"word {word}")

        response = self.get(page=2)

        self.assertContains(response, "Dune 11")
        self.assertNotContains(response, "Too many searches at once")

    def test_reading_several_pages_costs_one_search(self):
        for word in range(SEARCH_RATELIMIT - 1):
            self.get(q=f"word {word}")

        response = self.get(page=5)

        self.assertContains(response, "Dune 41")
        self.assertNotContains(response, "Too many searches at once")

    def test_the_search_is_read_no_deeper_than_its_ceiling(self):
        last = MAX_TMDB_PAGES * 2
        response = self.get(page=last + 3)

        self.assertEqual(max(self.pages_asked()), MAX_TMDB_PAGES)
        self.assertNotContains(response, "data-page-sentinel")

    def test_a_full_screenful_offers_the_next_without_reading_it(self):
        response = self.get(page=2)

        self.assertContains(response, "data-page-sentinel")
        self.assertEqual(self.pages_asked(), [1])

    def test_the_heading_counts_only_what_has_been_read_while_more_remains(self):
        response = self.get()

        self.assertContains(response, "At least 20 results")
        self.assertNotContains(response, f"{MAX_TMDB_PAGES * 20} results")

    def test_people_never_crowd_out_titles(self):
        """ "amelie" read a hundred answers over the blended search and found fifteen
        titles among the people. Films and series are asked apart instead."""
        self.get()

        endpoints = {call.args[0] for call in self.connector.search_page.call_args_list}
        self.assertNotIn("multi", endpoints)
        self.assertLessEqual({"movie", "tv"}, endpoints)

    def test_a_short_answer_is_counted_exactly(self):
        self.total_pages = 1

        response = self.get(page=2)

        self.assertContains(response, "20 results")
        self.assertNotContains(response, "data-page-sentinel")


class FilmsAndSeriesMergedTests(SimpleTestCase):
    """Films and series are asked apart and merged a page at a time, by popularity."""

    def setUp(self):
        cache.clear()
        patcher = patch("moviebuff.catalogue_search.TMDbConnector")
        self.connector = patcher.start().return_value
        self.addCleanup(patcher.stop)
        extras = patch("moviebuff.search._attach_movie_extras")
        extras.start()
        self.addCleanup(extras.stop)
        self.pages = {
            ("movie", 1): [{"id": 1, "title": "Film A", "popularity": 5.0}],
            ("tv", 1): [{"id": 2, "name": "Series B", "popularity": 50.0}],
            ("movie", 2): [{"id": 3, "title": "Film C", "popularity": 900.0}],
            ("tv", 2): [],
        }
        self.connector.search_page.side_effect = lambda endpoint, query, page=1, **_: {
            "results": self.pages.get((endpoint, page), []),
            "total_pages": 2,
            "total_results": 2,
        }

    def order(self):
        found = find("x", wanted=100, spend=lambda: True)
        return [(hit["media_type"], hit["id"]) for hit in found.hits]

    def test_a_more_popular_series_comes_before_a_film_of_the_same_page(self):
        self.assertEqual(self.order()[:2], [("tv", 2), ("movie", 1)])

    def test_a_later_page_never_goes_ahead_of_an_earlier_one(self):
        """However popular: what a screenful shows must not change as more is read."""
        self.assertEqual(self.order()[-1], ("movie", 3))

    def test_every_hit_says_which_kind_it_is(self):
        self.assertEqual({kind for kind, _id in self.order()}, {"movie", "tv"})
