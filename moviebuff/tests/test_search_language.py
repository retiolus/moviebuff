"""A search answers in the reader's language.

TMDB answers in English unless told otherwise: a French reader looking for
Amélie was shown "Amélie" and an English summary, not the title they know.
"""

from unittest.mock import patch

from django.conf import settings
from django.core.cache import cache
from django.test import TestCase
from django.urls import reverse
from django.utils import translation

from moviebuff.tests.tmdb_answers import by_endpoint

AMELIE_FR = {
    "media_type": "movie",
    "id": 194,
    "title": "Le Fabuleux Destin d'Amélie Poulain",
    "original_title": "Le Fabuleux Destin d'Amélie Poulain",
    "release_date": "2001-04-25",
}


class SearchLanguageTests(TestCase):
    def setUp(self):
        # A request in French leaves French active in this thread; hand the
        # next test the language it expects.
        self.addCleanup(translation.activate, settings.LANGUAGE_CODE)
        cache.clear()
        patcher = patch("moviebuff.catalogue_search.TMDbConnector")
        self.connector = patcher.start().return_value
        self.addCleanup(patcher.stop)
        extras = patch("moviebuff.search._attach_movie_extras")
        extras.start()
        self.addCleanup(extras.stop)
        self.connector.search_page.side_effect = by_endpoint([AMELIE_FR])

    def search(self, language):
        return self.client.get(reverse("search"), {"q": "amelie"}, HTTP_ACCEPT_LANGUAGE=language)

    def language_asked(self):
        return self.connector.search_page.call_args.kwargs["language"]

    def test_a_french_reader_is_answered_in_french(self):
        response = self.search("fr")

        self.assertEqual(self.language_asked(), "fr")
        self.assertContains(response, "Le Fabuleux Destin d")

    def test_an_english_reader_is_answered_in_english(self):
        self.search("en")

        self.assertEqual(self.language_asked(), "en")

    def test_one_language_s_answer_is_not_served_to_another(self):
        self.search("fr")
        asked_once = self.connector.search_page.call_count
        self.search("en")

        self.assertEqual(self.connector.search_page.call_count, 2 * asked_once)
