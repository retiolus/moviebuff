"""Genres are stored and matched in TMDB's English words, and shown in the reader's."""

from django.test import SimpleTestCase
from django.utils import translation

from moviebuff.catalogue_language import genre_name


class GenreNameTests(SimpleTestCase):
    def test_a_genre_is_named_in_the_reader_s_language(self):
        with translation.override("fr"):
            self.assertEqual(genre_name("Comedy"), "Comédie")
            self.assertEqual(genre_name("Sci-Fi & Fantasy"), "Science-Fiction & Fantastique")
        with translation.override("en"):
            self.assertEqual(genre_name("Comedy"), "Comedy")

    def test_a_genre_this_site_does_not_know_keeps_its_own_word(self):
        with translation.override("fr"):
            self.assertEqual(genre_name("Anime"), "Anime")
