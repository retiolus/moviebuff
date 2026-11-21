"""The same precedence rule over a show, a season or an episode.

A series has one wrinkle a film does not: the same id can be paired with any of
three levels, and exactly one column may hold it. Taking an id over therefore has
to put the other two down, or the row breaks the constraint that keeps a subject
single.
"""

from django.test import TestCase

from moviebuff.catalogues import SOURCE_MAPPING, SOURCE_PEER, SOURCE_TMDB
from tv.models import TvEpisode, TvExternalId, TvSeason, TvShow
from tv.selectors import resolve_subject
from tv.services.external_ids import remember_external_id


class TvIdProvenanceTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        cls.show = TvShow.objects.create(tmdb_id=1396, title="Breaking Bad")
        cls.other = TvShow.objects.create(tmdb_id=1399, title="Game of Thrones")
        cls.season = TvSeason.objects.create(show=cls.show, season_number=2)
        cls.episode = TvEpisode.objects.create(season=cls.season, episode_number=1)

    def test_what_tmdb_says_beats_a_peer_that_got_there_first(self):
        # The regression provenance exists to stop: a show's own TMDB record is
        # the best word there is on its IMDb id, and it used to lose the race.
        remember_external_id(self.other, "imdb", "tt0903747", source=SOURCE_PEER)

        remember_external_id(self.show, "imdb", "tt0903747", source=SOURCE_TMDB)

        self.assertEqual(resolve_subject("imdb", "tt0903747"), self.show)

    def test_a_peer_does_not_take_an_id_tmdb_gave_us(self):
        remember_external_id(self.show, "imdb", "tt0903747", source=SOURCE_TMDB)

        remember_external_id(self.other, "imdb", "tt0903747", source=SOURCE_PEER)

        self.assertEqual(resolve_subject("imdb", "tt0903747"), self.show)

    def test_an_id_moved_to_another_level_leaves_the_first_one_empty(self):
        # The anime catalogues number a season as its own entry, so an id filed
        # against a show really does get moved down to one.
        remember_external_id(self.show, "mal", 43, source=SOURCE_PEER)

        remember_external_id(self.season, "mal", 43, source=SOURCE_MAPPING)

        external = TvExternalId.objects.get()
        self.assertIsNone(external.show_id)
        self.assertEqual(external.season_id, self.season.pk)
        self.assertIsNone(external.episode_id)
        self.assertEqual(external.level, "season")
        self.assertEqual(resolve_subject("mal", "43"), self.season)

    def test_an_id_moved_down_to_an_episode_lands_on_that_one_alone(self):
        remember_external_id(self.season, "mal", 43, source=SOURCE_PEER)

        remember_external_id(self.episode, "mal", 43, source=SOURCE_MAPPING)

        external = TvExternalId.objects.get()
        self.assertEqual(external.level, "episode")
        self.assertEqual(resolve_subject("mal", "43"), self.episode)

    def test_the_same_subject_at_the_same_level_is_only_held_better(self):
        remember_external_id(self.season, "mal", 43, source=SOURCE_PEER)

        remember_external_id(self.season, "mal", 43, source=SOURCE_MAPPING)

        self.assertEqual(TvExternalId.objects.count(), 1)
        self.assertEqual(TvExternalId.objects.get().source, SOURCE_MAPPING)

    def test_a_lesser_source_cannot_give_a_second_number_at_one_catalogue(self):
        remember_external_id(self.show, "mal", 290, source=SOURCE_MAPPING)

        self.assertIsNone(remember_external_id(self.show, "mal", 999, source=SOURCE_PEER))
        self.assertIsNone(resolve_subject("mal", "999"))

    def test_a_season_may_carry_its_own_number_beside_the_series(self):
        # The normal shape of an anime: one number for the series, another for
        # each season. They are claims about different subjects, so neither
        # contradicts the other.
        remember_external_id(self.show, "mal", 290, source=SOURCE_MAPPING)

        remember_external_id(self.season, "mal", 396, source=SOURCE_MAPPING)

        self.assertEqual(resolve_subject("mal", "290"), self.show)
        self.assertEqual(resolve_subject("mal", "396"), self.season)

    def test_taking_an_id_over_merges_nothing(self):
        remember_external_id(self.other, "mal", 43, source=SOURCE_PEER)

        remember_external_id(self.show, "mal", 43, source=SOURCE_MAPPING)

        self.assertEqual(TvShow.objects.count(), 2)
        self.assertEqual(TvExternalId.objects.count(), 1)
