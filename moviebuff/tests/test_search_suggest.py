"""The search field suggests a few titles as a reader types.

An addition only: the field stays a form that submits to the full search, with
or without script. Suggestions answer from the same kept TMDB pages as the
search, and spend a budget of their own.
"""

from unittest.mock import patch

from django.contrib.auth import get_user_model
from django.test import TestCase
from django.urls import reverse

from moviebuff.search import SUGGEST_RATELIMIT, SUGGESTIONS
from moviebuff.tests.tmdb_answers import by_endpoint

HITS = [
    {"media_type": "movie", "id": n, "title": f"Dune {n}", "popularity": 10 - n}
    for n in range(1, 9)
] + [{"media_type": "tv", "id": 90228, "name": "Dune: Prophecy", "popularity": 50}]


class SuggestTests(TestCase):
    def setUp(self):
        # Only a member's request may reach out (moviebuff.throttle.may_reach_out).
        self.client.force_login(get_user_model().objects.create_user(username="signed_in_reader"))
        patcher = patch("moviebuff.catalogue_search.TMDbConnector")
        self.connector = patcher.start().return_value
        self.addCleanup(patcher.stop)
        self.connector.search_page.side_effect = by_endpoint(HITS)

    def suggest(self, q, **extra):
        return self.client.get(reverse("search_suggest"), {"q": q}, **extra)

    def test_a_few_titles_are_suggested_each_leading_to_its_page(self):
        response = self.suggest("dune")

        self.assertEqual(len(response.context["suggestions"]), SUGGESTIONS)
        self.assertContains(response, reverse("tv_tmdb_redirect", args=[90228]))
        self.assertContains(response, reverse("handle_movie_redirect", args=[1]))

    def test_the_full_search_is_one_step_away(self):
        self.assertContains(self.suggest("dune"), f"{reverse('search')}?q=dune")

    def test_two_letters_suggest_nothing_and_ask_nothing(self):
        response = self.suggest("du")

        self.assertEqual(response.context["suggestions"], [])
        self.connector.search_page.assert_not_called()

    def test_a_handle_a_hashtag_or_a_link_is_not_a_title(self):
        for q in ("@alice", "#movie", "https://example.com/notes/1"):
            self.assertEqual(self.suggest(q).context["suggestions"], [])
        self.connector.search_page.assert_not_called()

    def test_typing_the_same_words_again_asks_tmdb_nothing_more(self):
        self.suggest("dune")
        asked = self.connector.search_page.call_count
        self.suggest("Dune ")

        self.assertEqual(self.connector.search_page.call_count, asked)

    def test_the_search_that_follows_is_already_half_answered(self):
        self.suggest("dune")
        asked = self.connector.search_page.call_count
        with patch("moviebuff.search._attach_movie_extras"):
            self.client.get(reverse("search"), {"q": "dune"})

        self.assertEqual(self.connector.search_page.call_count, asked)

    def test_a_client_past_its_budget_gets_an_empty_list_not_an_error(self):
        for n in range(SUGGEST_RATELIMIT):
            self.suggest(f"word {n}")

        response = self.suggest("another word")

        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.context["suggestions"], [])

    def test_suggestions_do_not_spend_the_search_budget(self):
        for n in range(SUGGEST_RATELIMIT):
            self.suggest(f"word {n}")
        with patch("moviebuff.search._attach_movie_extras"):
            response = self.client.get(reverse("search"), {"q": "fresh words"})

        self.assertNotContains(response, "Too many searches at once")

    def test_the_field_asks_for_suggestions_and_stays_a_form(self):
        page = self.client.get(reverse("search")).content.decode()

        self.assertIn(f'hx-get="{reverse("search_suggest")}"', page)
        self.assertIn(f'action="{reverse("search")}"', page)
        self.assertIn('id="search-suggestions"', page)
