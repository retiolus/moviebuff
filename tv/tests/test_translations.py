"""A series' title and summary are shown in the reader's language.

The series' side of movies/tests/test_translations.py: TMDB fills a show in
English unless asked, and one row serves every reader.
"""

from unittest.mock import Mock

from django.test import TestCase
from django.utils import translation

from tv.models import TvShow
from tv.services.catalogue import SHOW_SECTIONS, _show_is_stale, ensure_show

DETAILS = {
    "id": 64439,
    "name": "The Bureau",
    "original_name": "Le Bureau des légendes",
    "overview": "Inside the DGSE…",
    "seasons": [],
    "translations": {
        "translations": [
            {
                "iso_639_1": "fr",
                "iso_3166_1": "FR",
                "data": {"name": "Le Bureau des légendes", "overview": "Au cœur de la DGSE…"},
            },
            {"iso_639_1": "en", "iso_3166_1": "US", "data": {"name": "The Bureau"}},
        ]
    },
}


def a_connector(details=DETAILS):
    connector = Mock()
    connector.get_tv_details.return_value = details
    return connector


class SeriesInTheReaderLanguageTests(TestCase):
    def test_the_show_is_asked_for_with_its_translations(self):
        self.assertIn("translations", SHOW_SECTIONS)

    def test_a_french_reader_reads_the_french_title_and_summary(self):
        show = ensure_show(64439, connector=a_connector())

        with translation.override("fr"):
            self.assertEqual(show.display_title, "Le Bureau des légendes")
            self.assertEqual(show.display_overview, "Au cœur de la DGSE…")

    def test_an_english_reader_reads_the_english_one(self):
        show = ensure_show(64439, connector=a_connector())

        with translation.override("en"):
            self.assertEqual(show.display_title, "The Bureau")
            self.assertEqual(show.display_overview, "Inside the DGSE…")

    def test_what_travels_to_other_servers_is_left_as_it_was(self):
        show = ensure_show(64439, connector=a_connector())

        self.assertEqual(show.title, "The Bureau")

    def test_a_series_held_from_before_is_read_again(self):
        show = TvShow.objects.create(tmdb_id=64439, title="The Bureau")

        self.assertTrue(_show_is_stale(show))

    def test_a_series_tmdb_had_none_for_is_not_read_again_each_visit(self):
        show = ensure_show(64439, connector=a_connector({**DETAILS, "translations": None}))

        self.assertEqual(show.translations, {})
        self.assertFalse(_show_is_stale(show))
