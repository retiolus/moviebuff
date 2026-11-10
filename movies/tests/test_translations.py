"""A film's title and summary are shown in the reader's language.

TMDB fills the catalogue in English unless asked, and the catalogue is one row
shared by every reader: a French reader opening Amélie read "Amélie" over an
English summary. A refresh now keeps TMDB's translations for the languages the
site speaks, and a page shows the reader's. What travels to other servers stays
the stored title.
"""

from unittest.mock import Mock

from django.test import SimpleTestCase, TestCase
from django.utils import translation

from moviebuff.catalogue_language import translations_from
from movies.models import Movie
from movies.services import _needs_refresh, refresh_movie

TRANSLATIONS = {
    "translations": [
        {
            "iso_639_1": "fr",
            "iso_3166_1": "CA",
            "data": {"title": "Le fabuleux destin (Québec)", "overview": "Version du Québec."},
        },
        {
            "iso_639_1": "fr",
            "iso_3166_1": "FR",
            "data": {
                "title": "Le Fabuleux Destin d'Amélie Poulain",
                "overview": "Amélie, une jeune serveuse dans un bar de Montmartre…",
            },
        },
        {
            "iso_639_1": "en",
            "iso_3166_1": "US",
            "data": {"title": "Amélie", "overview": "At a tiny Parisian café…"},
        },
        {"iso_639_1": "de", "iso_3166_1": "DE", "data": {"title": "Die fabelhafte Welt"}},
    ]
}

PAYLOAD = {
    "title": "Amélie",
    "original_title": "Le Fabuleux Destin d'Amélie Poulain",
    "overview": "At a tiny Parisian café…",
    "release_date": "2001-04-25",
    "translations": TRANSLATIONS,
}


class TranslationsFromTests(SimpleTestCase):
    def test_the_site_s_languages_are_kept_and_no_other(self):
        kept = translations_from(PAYLOAD)

        self.assertEqual(set(kept), {"en", "fr"})

    def test_the_country_the_site_means_by_a_language_wins(self):
        self.assertEqual(translations_from(PAYLOAD)["fr"]["title"], PAYLOAD["original_title"])

    def test_an_empty_field_is_left_out_rather_than_kept_blank(self):
        payload = {
            "translations": {
                "translations": [
                    {
                        "iso_639_1": "fr",
                        "iso_3166_1": "FR",
                        "data": {"title": "", "overview": "Résumé"},
                    }
                ]
            }
        }

        self.assertEqual(translations_from(payload), {"fr": {"overview": "Résumé"}})

    def test_a_payload_without_the_section_says_nothing(self):
        self.assertIsNone(translations_from({"title": "Amélie"}))

    def test_a_series_name_is_its_title(self):
        payload = {
            "translations": {
                "translations": [
                    {
                        "iso_639_1": "fr",
                        "iso_3166_1": "FR",
                        "data": {"name": "Le Bureau des légendes"},
                    }
                ]
            }
        }

        self.assertEqual(translations_from(payload)["fr"]["title"], "Le Bureau des légendes")


class FilmInTheReaderLanguageTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        cls.movie = Movie.objects.create(tmdb_id=194, title="Amélie", overview="")

    def refresh(self, payload=PAYLOAD):
        connector = Mock()
        connector.get_movie_details.return_value = payload
        refresh_movie(self.movie, connector=connector)
        self.movie.refresh_from_db()
        return connector

    def test_a_refresh_asks_for_the_translations(self):
        connector = self.refresh()

        self.assertIn("translations", connector.get_movie_details.call_args.kwargs["append"])

    def test_a_french_reader_reads_the_french_title_and_summary(self):
        self.refresh()

        with translation.override("fr"):
            self.assertEqual(self.movie.display_title, "Le Fabuleux Destin d'Amélie Poulain")
            self.assertTrue(self.movie.display_overview.startswith("Amélie, une jeune"))

    def test_an_english_reader_reads_the_english_one(self):
        self.refresh()

        with translation.override("en"):
            self.assertEqual(self.movie.display_title, "Amélie")

    def test_what_travels_to_other_servers_is_left_as_it_was(self):
        self.refresh()

        self.assertEqual(self.movie.title, "Amélie")

    def test_a_language_tmdb_has_no_translation_for_falls_back(self):
        self.movie.translations = {}
        self.movie.save()

        with translation.override("fr"):
            self.assertEqual(self.movie.display_title, "Amélie")

    def test_a_film_never_asked_is_asked_again(self):
        self.assertTrue(_needs_refresh(self.movie))

    def test_a_film_asked_that_had_none_is_not_asked_every_visit(self):
        self.refresh({**PAYLOAD, "translations": {"translations": []}})

        self.assertEqual(self.movie.translations, {})
        self.assertIsNotNone(self.movie.translations)

    def test_a_film_in_the_reader_s_own_language_is_read_under_its_own_title(self):
        """TMDB leaves the French title of a French film empty: it is the original."""
        self.movie.original_language = "fr"
        self.movie.original_title = "Le Fabuleux Destin d'Amélie Poulain"
        self.movie.translations = {"fr": {"overview": "Amélie, une jeune serveuse…"}}
        self.movie.save()

        with translation.override("fr"):
            self.assertEqual(self.movie.display_title, "Le Fabuleux Destin d'Amélie Poulain")
        with translation.override("en"):
            self.assertEqual(self.movie.display_title, "Amélie")
