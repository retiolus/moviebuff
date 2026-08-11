"""A long list is read by scrolling it, and the scroll asks for the rest.

The address of what comes next has to be the address of *this* list — the tab
being read, the words searched for — or continuing it would start it over
somewhere else.
"""

from django.test import RequestFactory, SimpleTestCase

from moviebuff.pagination import page_of


class WhatComesNextTests(SimpleTestCase):
    def setUp(self):
        self.factory = RequestFactory()

    def test_the_rest_of_the_list_is_the_rest_of_this_list(self):
        request = self.factory.get("/dashboard/", {"tab": "watched"})

        _page, next_page_url = page_of(request, list(range(30)), 12)

        self.assertIn("tab=watched", next_page_url)
        self.assertIn("page=2", next_page_url)
        self.assertTrue(next_page_url.startswith("/dashboard/?"))

    def test_a_search_keeps_the_words_that_were_searched_for(self):
        request = self.factory.get("/search/", {"q": "le cercle rouge"})

        _page, next_page_url = page_of(request, list(range(30)), 10)

        # Written for a browser to follow, not for a page to print: the space is
        # encoded, and the separator is an ampersand rather than an entity.
        self.assertIn("q=le+cercle+rouge", next_page_url)
        self.assertNotIn("&amp;", next_page_url)

    def test_the_end_of_the_list_continues_nowhere(self):
        request = self.factory.get("/dashboard/", {"page": "3"})

        page, next_page_url = page_of(request, list(range(30)), 12)

        self.assertEqual(page.number, 3)
        self.assertEqual(next_page_url, "")

    def test_a_page_nobody_could_have_asked_for_is_the_last_one(self):
        request = self.factory.get("/dashboard/", {"page": "900"})

        page, next_page_url = page_of(request, list(range(30)), 12)

        self.assertEqual(page.number, 3)
        self.assertEqual(next_page_url, "")
