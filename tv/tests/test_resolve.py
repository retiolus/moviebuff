"""resolve_subject: an external reference back to the canonical subject.

The renumbering case from the design — TheTVDB's S11E3 for what TMDB airs as
S10E1 — must land on the one canonical episode, never a duplicate.
"""

from django.test import TestCase

from tv.models import (
    TVDB_AIRED,
    TvEpisode,
    TvExternalId,
    TvSeason,
    TvShow,
    TvSourceNumbering,
)
from tv.selectors import Positional, resolve_subject
from tv.services.external_ids import remember_external_id


class ResolveSubjectTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        # A show whose official season 10 is TheTVDB's season 11.
        cls.show = TvShow.objects.create(tmdb_id=204244, title="La isla de las tentaciones")
        cls.season = TvSeason.objects.create(show=cls.show, season_number=10)
        cls.episode = TvEpisode.objects.create(
            season=cls.season, tmdb_episode_id=5551, episode_number=1
        )
        TvSourceNumbering.objects.create(
            episode=cls.episode,
            ordering_scheme=TVDB_AIRED,
            season_number=11,
            episode_number=3,
            offset=1,
        )

    def test_the_tmdb_show_id_resolves_the_show(self):
        self.assertEqual(resolve_subject("tmdb", 204244), self.show)

    def test_the_tmdb_episode_id_resolves_the_episode(self):
        self.assertEqual(resolve_subject("tmdb_episode", 5551), self.episode)

    def test_a_secondary_id_resolves_once_it_is_remembered(self):
        self.assertIsNone(resolve_subject("tvdb_episode", "8899"))
        remember_external_id(self.episode, "tvdb_episode", "8899")
        self.assertEqual(resolve_subject("tvdb_episode", "8899"), self.episode)

    def test_the_tvdb_numbering_lands_on_the_canonical_episode(self):
        found = resolve_subject(
            positional=Positional(self.show, TVDB_AIRED, season_number=11, episode_number=3)
        )
        self.assertEqual(found, self.episode)

    def test_the_canonical_numbering_needs_no_projection_row(self):
        found = resolve_subject(
            positional=Positional(self.show, "tmdb_aired", season_number=10, episode_number=1)
        )
        self.assertEqual(found, self.episode)

    def test_an_external_id_wins_over_a_position(self):
        # Provider path is tried before the positional fallback even when both
        # are given: the id is certain, the position is only a guess.
        remember_external_id(self.episode, "trakt", "42")
        found = resolve_subject(
            "trakt",
            "42",
            positional=Positional(self.show, TVDB_AIRED, season_number=99, episode_number=99),
        )
        self.assertEqual(found, self.episode)

    def test_nothing_matches_returns_none(self):
        self.assertIsNone(resolve_subject("imdb", "tt0000000"))
        self.assertIsNone(
            resolve_subject(
                positional=Positional(self.show, TVDB_AIRED, season_number=99, episode_number=99)
            )
        )
        self.assertIsNone(resolve_subject())

    def test_a_non_numeric_tmdb_value_resolves_to_none(self):
        self.assertIsNone(resolve_subject("tmdb", "not-a-number"))
        self.assertIsNone(resolve_subject("tmdb_episode", "NaN"))


class RememberExternalIdTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        cls.show = TvShow.objects.create(tmdb_id=1, title="Show")

    def test_the_same_pairing_is_remembered_once(self):
        first = remember_external_id(self.show, "tvdb", "77")
        second = remember_external_id(self.show, "tvdb", "77")
        self.assertEqual(first, second)

    def test_the_first_binding_wins(self):
        other = TvShow.objects.create(tmdb_id=2, title="Other")
        remember_external_id(self.show, "tvdb", "77")
        rebound = remember_external_id(other, "tvdb", "77")
        # An id names one thing: the second call gets the first row, unchanged.
        self.assertEqual(rebound.subject, self.show)
        self.assertEqual(TvExternalId.objects.filter(provider="tvdb", value="77").count(), 1)
        self.assertEqual(resolve_subject("tvdb", "77"), self.show)

    def test_a_non_subject_is_rejected(self):
        with self.assertRaises(TypeError):
            remember_external_id(object(), "tvdb", "77")

    def test_a_canonical_anchor_is_refused(self):
        with self.assertRaises(ValueError):
            remember_external_id(self.show, "tmdb", "1")

    def test_an_empty_value_records_nothing(self):
        self.assertIsNone(remember_external_id(self.show, "tvdb", ""))
