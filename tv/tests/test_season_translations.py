"""A season and its episodes are shown in the reader's language.

TMDB gives no episode translations with a season, but a season asked in a
language comes back with every episode in it translated: one call per language,
not one per episode. A name TMDB makes up for an episode it has no title for
("Épisode 2") does not replace the real one.
"""

from importlib import import_module
from unittest.mock import Mock

import requests
from django.apps import apps
from django.test import TestCase, override_settings
from django.utils import translation

from tv.models import TvSeason, TvShow
from tv.services.catalogue import ensure_season, refresh_season_episodes

step = import_module("tv.migrations.0031_read_again_seasons_left_without_translations")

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


SPANISH = {
    "season_number": 1,
    "name": "Temporada 1",
    "overview": "Mark dirige a un equipo de oficinistas.",
    "episodes": [{"id": 1, "episode_number": 1, "name": "Buenas noticias", "overview": ""}],
}
NEXT_WEEK = {
    **ENGLISH,
    "episodes": [
        *ENGLISH["episodes"],
        {"id": 4, "episode_number": 4, "name": "The You You Are", "overview": ""},
    ],
}
FRENCH_NEXT_WEEK = {
    **FRENCH,
    "episodes": [
        *FRENCH["episodes"],
        {"id": 4, "episode_number": 4, "name": "Le toi que tu es", "overview": ""},
    ],
}


def a_connector(*, english=ENGLISH, french=FRENCH, refusing=()):
    def read(tv_id, number, append=None, language=None):
        if language in refusing:
            raise requests.HTTPError("503 Service Unavailable")
        return {"fr": french, "es": SPANISH}.get(language, english)

    connector = Mock()
    connector.get_tv_season_details.side_effect = read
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


class LanguageTmdbDidNotAnswerTests(TestCase):
    def setUp(self):
        self.show = TvShow.objects.create(tmdb_id=95396, title="Severance", translations={})

    def refresh(self, **connector):
        return refresh_season_episodes(self.show, 1, connector=a_connector(**connector))

    def test_what_was_stored_in_that_language_stays(self):
        self.refresh()

        season = self.refresh(refusing=["fr"])

        self.assertEqual(season.translations["fr"]["title"], "Saison 1")
        first = season.episodes.get(episode_number=1)
        self.assertEqual(first.translations["fr"]["title"], "Bonne nouvelle de l'enfer")

    def test_the_english_it_did_answer_with_is_still_written(self):
        self.refresh()
        renamed = {**ENGLISH, "name": "Season One"}

        season = self.refresh(english=renamed, refusing=["fr"])

        self.assertEqual(season.name, "Season One")

    def test_a_season_that_kept_its_text_is_not_asked_again_when_opened(self):
        self.refresh()
        self.refresh(refusing=["fr"])
        connector = a_connector()

        ensure_season(self.show, 1, connector=connector)

        self.assertFalse(connector.get_tv_season_details.called)

    @override_settings(LANGUAGES=[("en", "English"), ("fr", "French"), ("es", "Spanish")])
    def test_a_language_that_did_answer_is_replaced_beside_one_that_did_not(self):
        self.refresh()
        TvSeason.objects.filter(show=self.show).update(
            translations={"fr": {"title": "Saison 1"}, "es": {"title": "Vieja"}}
        )

        season = self.refresh(refusing=["fr"])

        self.assertEqual(season.translations["fr"], {"title": "Saison 1"})
        self.assertEqual(season.translations["es"]["title"], "Temporada 1")

    def test_a_season_never_translated_is_read_again_when_opened(self):
        season = self.refresh(refusing=["fr"])
        self.assertIsNone(season.translations)
        self.assertIsNone(season.episodes.get(episode_number=1).translations)

        ensure_season(self.show, 1, connector=a_connector())

        season.refresh_from_db()
        self.assertEqual(season.translations["fr"]["title"], "Saison 1")
        first = season.episodes.get(episode_number=1)
        self.assertEqual(first.translations["fr"]["title"], "Bonne nouvelle de l'enfer")

    def test_an_episode_just_aired_reads_in_english_until_its_season_is_read_again(self):
        self.refresh()
        season = self.refresh(english=NEXT_WEEK, refusing=["fr"])
        aired = season.episodes.get(episode_number=4)
        self.assertIsNone(aired.translations)
        with translation.override("fr"):
            self.assertEqual(aired.display_name, "The You You Are")

        self.refresh(english=NEXT_WEEK, french=FRENCH_NEXT_WEEK)

        aired.refresh_from_db()
        self.assertEqual(aired.translations["fr"]["title"], "Le toi que tu es")


class SeasonsLeftWithoutTranslationsTests(TestCase):
    def setUp(self):
        self.show = TvShow.objects.create(tmdb_id=95396, title="Severance", translations={})
        refresh_season_episodes(self.show, 1, connector=a_connector())
        self.season = TvSeason.objects.get(show=self.show)

    def emptied(self):
        TvSeason.objects.filter(pk=self.season.pk).update(translations={})
        self.season.episodes.update(translations={})

    def test_a_season_left_empty_gets_its_translations_back_when_opened(self):
        self.emptied()

        step.read_again(apps, None)
        ensure_season(self.show, 1, connector=a_connector())

        self.season.refresh_from_db()
        self.assertEqual(self.season.translations["fr"]["title"], "Saison 1")
        first = self.season.episodes.get(episode_number=1)
        self.assertEqual(first.translations["fr"]["title"], "Bonne nouvelle de l'enfer")

    def test_a_season_that_holds_translations_is_left_alone(self):
        step.read_again(apps, None)
        connector = a_connector()

        ensure_season(self.show, 1, connector=connector)

        self.assertFalse(connector.get_tv_season_details.called)
        self.season.refresh_from_db()
        self.assertEqual(self.season.translations["fr"]["title"], "Saison 1")

    def test_a_season_with_nothing_to_translate_costs_one_read(self):
        self.emptied()
        silent = {"name": "", "overview": "", "episodes": []}

        step.read_again(apps, None)
        ensure_season(self.show, 1, connector=a_connector(french=silent))
        again = a_connector(french=silent)
        ensure_season(self.show, 1, connector=again)

        self.assertFalse(again.get_tv_season_details.called)
        self.season.refresh_from_db()
        self.assertEqual(self.season.translations, {})
