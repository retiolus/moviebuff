"""Words in the search box that are not a title go where they belong."""

from unittest.mock import patch

from django.core.cache import cache
from django.test import TestCase
from django.urls import reverse


class HashtagSearchTests(TestCase):
    """A ``#word`` is what posts are filed under, and opens that page."""

    def setUp(self):
        cache.clear()

    def ask(self, query):
        with patch("moviebuff.catalogue_search.TMDbConnector") as connector:
            response = self.client.get(reverse("search"), {"q": query})
        return response, connector

    def test_a_hashtag_opens_what_is_filed_under_it(self):
        response, connector = self.ask("#Movie")

        self.assertRedirects(
            response, reverse("tag_timeline", args=["movie"]), fetch_redirect_response=False
        )
        connector.assert_not_called()

    def test_a_hash_followed_by_several_words_is_searched_for(self):
        response, connector = self.ask("#1 cheerleader camp")

        self.assertEqual(response.status_code, 200)
        connector.return_value.search_page.assert_called()

    def test_a_hash_alone_is_searched_for(self):
        response, _ = self.ask("#")

        self.assertEqual(response.status_code, 200)
