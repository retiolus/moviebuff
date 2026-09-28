"""A season and its episodes are shown in the reader's language.

TMDB gives no episode translations with a season, but a season asked in a
language comes back with every episode in it translated: one call per language,
not one per episode. A name TMDB makes up for an episode it has no title for
("Épisode 2") does not replace the real one.
"""

from unittest.mock import Mock

from django.test import TestCase
from django.utils import translation

from tv.models import TvSeason, TvShow
from tv.services import ensure_season, refresh_season_episodes

ENGLISH = {
    "season_number": 1,
    "name": "Season 1",
    "overview": "Mark leads a team of office workers.",
    "episodes": [
        {"id": 1, "episode_number": 1, "name": "Good News About Hell", "overview": "Mark is…"},
        {"id": 2, "episode_number": 2, "name": "Half Loop", "overview": ""},
        {"id": 3, "episode_number": 3, "name": "Episode 3", "overview": ""},
    ],
}
FRENCH = {
    "season_number": 1,
    "name": "Saison 1",
    "overview": "Mark dirige une équipe d'employés.",
    "episodes": [
        {"id": 1, "episode_number": 1, "name": "Bonne nouvelle de l'enfer", "overview": "Mark…"},
        {"id": 2, "episode_number": 2, "name": "Épisode 2", "overview": ""},
        {"id": 3, "episode_number": 3, "name": "Épisode 3", "overview": ""},
    ],
}


def a_connector():
    connector = Mock()
    connector.get_tv_season_details.side_effect = lambda tv_id, number, **asked: (
        FRENCH if asked.get("language") == "fr" else ENGLISH
    )
    return connector


class SeasonInTheReaderLanguageTests(TestCase):
    def setUp(self):
        self.show = TvShow.objects.create(tmdb_id=95396, title="Severance", translations={})

    def refresh(self):
        connector = a_connector()
        season = refresh_season_episodes(self.show, 1, connector=connector)
        return season, connector

    def test_the_season_is_asked_once_more_per_other_language(self):
        _, connector = self.refresh()

        languages = [
            call.kwargs.get("language") for call in connector.get_tv_season_details.call_args_list
        ]
        self.assertEqual(languages, [None, "fr"])

    def test_a_french_reader_reads_the_season_and_its_episodes_in_french(self):
        season, _ = self.refresh()
        first = season.episodes.get(episode_number=1)

        with translation.override("fr"):
            self.assertEqual(season.display_name, "Saison 1")
            self.assertEqual(season.display_overview, "Mark dirige une équipe d'employés.")
            self.assertEqual(first.display_name, "Bonne nouvelle de l'enfer")
        with translation.override("en"):
            self.assertEqual(first.display_name, "Good News About Hell")

    def test_a_made_up_name_does_not_replace_a_real_title(self):
        season, _ = self.refresh()

        with translation.override("fr"):
            self.assertEqual(season.episodes.get(episode_number=2).display_name, "Half Loop")

    def test_but_it_does_replace_a_made_up_one(self):
        season, _ = self.refresh()

        with translation.override("fr"):
            self.assertEqual(season.episodes.get(episode_number=3).display_name, "Épisode 3")

    def test_a_season_held_from_before_is_read_again_when_opened(self):
        self.refresh()
        TvSeason.objects.filter(show=self.show).update(translations=None)
        connector = a_connector()

        ensure_season(self.show, 1, connector=connector)

        self.assertTrue(connector.get_tv_season_details.called)
        self.assertIsNotNone(TvSeason.objects.get(show=self.show).translations)

    def test_a_season_read_with_its_translations_is_not_read_again(self):
        self.refresh()
        connector = a_connector()

        ensure_season(self.show, 1, connector=connector)

        self.assertFalse(connector.get_tv_season_details.called)
