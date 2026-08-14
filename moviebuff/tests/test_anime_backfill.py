"""Applying the anime mapping to a catalogue, including the one merge it can do.

The backfill writes to the two identity tables and, in one narrow case, deletes a
row. That case is the point of the whole exercise — a film known here only
because a peer mentioned it, finally placed — and it is also the one that must
never fire on a film that merely got mislabelled.
"""

from django.test import TestCase

from connectors.anime_lists_connector import AnimeMapping
from moviebuff.anime_backfill import apply_mappings
from moviebuff.catalogues import MOVIE, SOURCE_MAPPING, SOURCE_PEER, TV
from movies.models import Movie, MovieExternalId
from movies.selectors import resolve_movie
from movies.services import remember_external_id as remember_movie_id
from tv.models import TvExternalId, TvSeason, TvShow
from tv.selectors import resolve_subject

MONONOKE = AnimeMapping(
    kind=MOVIE, tmdb_id=128, ids={"mal": "164", "anidb": "7", "kitsu": "142"}
)


class MovieBackfillTests(TestCase):
    def setUp(self):
        self.film = Movie.objects.create(
            tmdb_id=128, title="Princess Mononoke", overview="", tmdb_poster_path=""
        )

    def test_the_ids_of_a_film_we_hold_are_filed_on_the_mapping_word(self):
        report = apply_mappings([MONONOKE])

        self.assertEqual(resolve_movie("mal", "164"), self.film)
        self.assertEqual(resolve_movie("anidb", "7"), self.film)
        self.assertEqual(MovieExternalId.objects.first().source, SOURCE_MAPPING)
        self.assertEqual((report.titles, report.ids, report.unknown), (1, 3, 0))

    def test_a_film_this_server_does_not_hold_is_counted_and_not_catalogued(self):
        # The mapping covers some 8000 titles; importing them would be a
        # different thing from filing the ids of the ones that are here.
        report = apply_mappings(
            [AnimeMapping(kind=MOVIE, tmdb_id=99999, ids={"mal": "1"})]
        )

        self.assertEqual(Movie.objects.count(), 1)
        self.assertEqual((report.unknown, report.titles), (1, 0))

    def test_a_dry_run_counts_everything_and_writes_nothing(self):
        report = apply_mappings([MONONOKE], dry_run=True)

        self.assertEqual(MovieExternalId.objects.count(), 0)
        self.assertEqual((report.titles, report.ids), (1, 3))

    def test_a_film_known_only_from_a_peers_note_is_folded_into_the_anchor(self):
        # It has no number of its own: it exists because somebody's note named a
        # title nothing here could place, and the mapping has just placed it.
        nameless = Movie.objects.create(title="Mononoke Hime", overview="", tmdb_poster_path="")
        remember_movie_id(nameless, "mal", "164", source=SOURCE_PEER)

        report = apply_mappings([MONONOKE])

        self.assertEqual(Movie.objects.count(), 1)
        self.assertEqual(Movie.objects.get().tmdb_id, 128)
        self.assertEqual(report.merged, 1)

    def test_a_dry_run_reports_the_merge_without_making_it(self):
        nameless = Movie.objects.create(title="Mononoke Hime", overview="", tmdb_poster_path="")
        remember_movie_id(nameless, "mal", "164", source=SOURCE_PEER)

        report = apply_mappings([MONONOKE], dry_run=True)

        self.assertEqual(Movie.objects.count(), 2)
        self.assertEqual(report.merged, 1)

    def test_a_film_with_its_own_number_is_never_folded_in(self):
        # Two films that each have an anchor are two films. Something mislabelled
        # one of them; the id moves, the rows stay.
        mislabelled = Movie.objects.create(
            tmdb_id=550, title="Fight Club", overview="", tmdb_poster_path=""
        )
        remember_movie_id(mislabelled, "mal", "164", source=SOURCE_PEER)

        report = apply_mappings([MONONOKE])

        self.assertEqual(Movie.objects.count(), 2)
        self.assertEqual(report.merged, 0)
        self.assertEqual(resolve_movie("mal", "164"), self.film)

    def test_running_it_twice_changes_nothing_the_second_time(self):
        apply_mappings([MONONOKE])

        second = apply_mappings([MONONOKE])

        self.assertEqual(MovieExternalId.objects.count(), 3)
        self.assertEqual(second.merged, 0)


class SeriesBackfillTests(TestCase):
    def setUp(self):
        self.show = TvShow.objects.create(tmdb_id=26209, title="Cowboy Bebop")

    def test_a_series_the_mapping_names_once_is_filed_against_the_series(self):
        apply_mappings([AnimeMapping(kind=TV, tmdb_id=26209, ids={"mal": "290"})])

        self.assertEqual(resolve_subject("mal", "290"), self.show)

    def test_a_season_the_mapping_names_is_filed_against_that_season(self):
        season = TvSeason.objects.create(show=self.show, season_number=2)

        apply_mappings(
            [AnimeMapping(kind=TV, tmdb_id=26209, ids={"mal": "396"}, season_number=2)]
        )

        self.assertEqual(resolve_subject("mal", "396"), season)

    def test_a_season_nobody_has_opened_yet_waits_rather_than_being_forced(self):
        # Seasons are read from TMDB when somebody opens one; reading a whole
        # series here to record an id would be the wrong trade.
        report = apply_mappings(
            [AnimeMapping(kind=TV, tmdb_id=26209, ids={"mal": "396"}, season_number=2)]
        )

        self.assertEqual(TvExternalId.objects.count(), 0)
        self.assertEqual((report.pending, report.titles), (1, 0))

    def test_the_seasons_of_one_series_each_keep_their_own_number(self):
        first = TvSeason.objects.create(show=self.show, season_number=1)
        second = TvSeason.objects.create(show=self.show, season_number=2)

        apply_mappings(
            [
                AnimeMapping(kind=TV, tmdb_id=26209, ids={"mal": "290"}, season_number=1),
                AnimeMapping(kind=TV, tmdb_id=26209, ids={"mal": "396"}, season_number=2),
            ]
        )

        self.assertEqual(resolve_subject("mal", "290"), first)
        self.assertEqual(resolve_subject("mal", "396"), second)
