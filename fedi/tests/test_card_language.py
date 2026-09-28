"""A card in the feed names its title in the reader's language.

The card named a film or a series as the catalogue stored it, in TMDB's
English, whoever read it. It now names it the way the title's own page does;
what travels to other servers is untouched.
"""

from django.test import TestCase
from django.utils import translation

from fedi.cards import _display_label, build_card
from fedi.services.tv import tv_subject_label
from movies.models import Movie
from tv.models import TvEpisode, TvSeason, TvShow

AMELIE = {"fr": {"title": "Le Fabuleux Destin d'Amélie Poulain"}}


class CardLanguageTests(TestCase):
    def test_a_film_card_is_named_in_the_reader_s_language(self):
        movie = Movie.objects.create(
            tmdb_id=194, title="Amélie", overview="", release_date="2001-04-25", translations=AMELIE
        )
        note = {"id": "https://peer.example/notes/1", "type": "Note", "content": "Watched"}

        with translation.override("fr"):
            card = build_card(note, movie=movie)
        self.assertEqual(card["headline"], "Le Fabuleux Destin d'Amélie Poulain (2001)")
        with translation.override("en"):
            self.assertEqual(build_card(note, movie=movie)["headline"], "Amélie (2001)")

    def test_an_episode_label_on_the_page_is_translated_and_on_the_wire_is_not(self):
        show = TvShow.objects.create(
            tmdb_id=95396, title="Severance", translations={"fr": {"title": "Severance (fr)"}}
        )
        season = TvSeason.objects.create(show=show, season_number=1, translations={})
        episode = TvEpisode.objects.create(
            season=season,
            episode_number=1,
            name="Good News About Hell",
            translations={"fr": {"title": "Bonne nouvelle de l'enfer"}},
        )
        with translation.override("fr"):
            self.assertEqual(
                _display_label(episode, "episode", show),
                "Severance (fr) S01E01 — Bonne nouvelle de l'enfer",
            )
            self.assertEqual(
                tv_subject_label(episode, "episode"), "Severance S01E01 — Good News About Hell"
            )
