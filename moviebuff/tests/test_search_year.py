"""A title followed by the year it came out is found.

"dune 2021" found nothing: TMDB was asked for a title called that. The year is
now read off the end and used to narrow the title, while the words as typed are
still asked, since the number may be part of the title.
"""

from datetime import date
from unittest.mock import patch

from django.contrib.auth import get_user_model
from django.core.cache import cache
from django.test import SimpleTestCase, TestCase
from django.urls import reverse

from moviebuff.catalogue_search import split_year

DUNE_2021 = {"id": 438631, "title": "Dune", "release_date": "2021-09-15"}
DUNE_SERIES = {"id": 90228, "name": "Dune: Prophecy", "first_air_date": "2024-11-17"}
WONDER_WOMAN_1984 = {
    "media_type": "movie",
    "id": 464052,
    "title": "Wonder Woman 1984",
    "release_date": "2020-12-16",
}


class SplitYearTests(SimpleTestCase):
    def test_a_trailing_year_is_read_off_with_or_without_brackets(self):
        for query in ("dune 2021", "dune (2021)"):
            with self.subTest(query=query):
                self.assertEqual(split_year(query), ("dune", 2021))

    def test_a_year_alone_is_a_title(self):
        self.assertEqual(split_year("1917"), ("1917", None))

    def test_a_number_no_film_can_date_from_is_part_of_the_title(self):
        self.assertEqual(split_year("blade runner 2049"), ("blade runner 2049", None))

    def test_next_year_is_still_a_year(self):
        upcoming = date.today().year + 1

        self.assertEqual(split_year(f"avatar {upcoming}"), ("avatar", upcoming))


class SearchByYearTests(TestCase):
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
        self.answers = {}
        self.connector.search_page.side_effect = self.answer

    def answer(self, endpoint, query, page=1, year=None, language=None):
        results = self.answers.get((endpoint, query, year), [])
        return {"results": results, "total_pages": 1, "total_results": len(results)}

    def asked(self):
        return [
            (call.args[0], call.args[1], call.kwargs.get("year"))
            for call in self.connector.search_page.call_args_list
        ]

    def search(self, q, **params):
        return self.client.get(reverse("search"), {"q": q, **params})

    def test_a_title_and_its_year_find_the_title_of_that_year(self):
        self.answers[("movie", "dune", 2021)] = [DUNE_2021]

        response = self.search("dune 2021")

        self.assertContains(response, reverse("handle_movie_redirect", args=[438631]))

    def test_both_kinds_are_narrowed_then_the_words_as_typed_asked(self):
        self.search("dune 2021")

        self.assertEqual(
            self.asked(),
            [
                ("movie", "dune", 2021),
                ("tv", "dune", 2021),
                ("movie", "dune 2021", None),
                ("tv", "dune 2021", None),
            ],
        )

    def test_a_series_is_found_by_the_year_it_started(self):
        self.answers[("tv", "dune", 2024)] = [DUNE_SERIES]

        response = self.search("dune 2024")

        self.assertContains(response, reverse("tv_tmdb_redirect", args=[90228]))

    def test_a_year_that_belongs_to_the_title_still_finds_it(self):
        self.answers[("movie", "wonder woman 1984", None)] = [WONDER_WOMAN_1984]

        response = self.search("wonder woman 1984")

        self.assertContains(response, reverse("handle_movie_redirect", args=[464052]))

    def test_what_both_questions_find_is_shown_once(self):
        self.answers[("movie", "dune", 2021)] = [DUNE_2021]
        self.answers[("movie", "dune 2021", None)] = [DUNE_2021]

        response = self.search("dune 2021")

        self.assertContains(response, "1 result")

    def test_a_narrowed_search_narrows_only_its_own_kind(self):
        self.search("dune 2021", type="tv")

        self.assertEqual(self.asked(), [("tv", "dune", 2021), ("tv", "dune 2021", None)])
