"""Reading the anime id mapping, and what its shape forces us to drop.

A film's TMDB id arrives as a list that may hold several; a series is named once per season.
"""

from django.test import SimpleTestCase

from connectors.anime_lists_connector import AnimeListsConnector, mappings_in
from moviebuff.catalogues import MOVIE, TV


def movie_entry(tmdb_ids, **overrides):
    entry = {
        "type": "MOVIE",
        "themoviedb_id": {"movie": tmdb_ids},
        "mal_id": 164,
        "anidb_id": 7,
    }
    entry.update(overrides)
    return entry


def tv_entry(tmdb_id, **overrides):
    entry = {"type": "TV", "themoviedb_id": {"tv": tmdb_id}, "mal_id": 290, "anidb_id": 1}
    entry.update(overrides)
    return entry


class MovieMappingTests(SimpleTestCase):
    def test_an_entry_naming_one_film_carries_its_cluster_across(self):
        (mapping,) = mappings_in([movie_entry([128], anilist_id=164, kitsu_id=142)])

        self.assertEqual(mapping.kind, MOVIE)
        self.assertEqual(mapping.tmdb_id, 128)
        self.assertIsNone(mapping.season_number)
        self.assertEqual(
            mapping.ids, {"mal": "164", "anidb": "7", "anilist": "164", "kitsu": "142"}
        )

    def test_an_entry_naming_several_films_names_none(self):
        self.assertEqual(mappings_in([movie_entry([128, 129])]), [])

    def test_a_film_is_never_given_an_imdb_id_here(self):
        (mapping,) = mappings_in([movie_entry([128], imdb_id=["tt0119698"])])

        self.assertNotIn("imdb", mapping.ids)

    def test_an_entry_with_nothing_but_its_tmdb_id_says_nothing(self):
        entry = {"type": "MOVIE", "themoviedb_id": {"movie": [128]}}

        self.assertEqual(mappings_in([entry]), [])


class SeriesMappingTests(SimpleTestCase):
    def test_a_series_named_once_is_filed_against_the_series(self):
        (mapping,) = mappings_in([tv_entry(26209, season={"tmdb": 1, "tvdb": 1})])

        self.assertEqual(mapping.kind, TV)
        self.assertEqual(mapping.tmdb_id, 26209)
        self.assertIsNone(mapping.season_number)

    def test_a_series_named_several_times_is_filed_season_by_season(self):
        mappings = mappings_in(
            [
                tv_entry(26209, mal_id=290, anidb_id=1, season={"tmdb": 1}),
                tv_entry(26209, mal_id=396, anidb_id=4, season={"tmdb": 2}),
                tv_entry(26209, mal_id=1124, anidb_id=6, season={"tmdb": 0}),
            ]
        )

        self.assertEqual([m.season_number for m in mappings], [1, 2, 0])
        self.assertEqual([m.ids["mal"] for m in mappings], ["290", "396", "1124"])

    def test_one_of_several_entries_with_no_season_number_is_dropped(self):
        # A number that is one of several does not name the whole series.
        mappings = mappings_in(
            [
                tv_entry(26209, mal_id=290, season={"tmdb": 1}),
                tv_entry(26209, mal_id=396, season={"tvdb": 2}),
            ]
        )

        self.assertEqual([m.ids["mal"] for m in mappings], ["290"])

    def test_where_an_entry_starts_inside_its_season_is_kept(self):
        # 397 series/season pairs are named more than once: the entry tells them apart.
        mappings = mappings_in(
            [
                tv_entry(26209, mal_id=290, season={"tmdb": 1}),
                tv_entry(26209, mal_id=396, season={"tmdb": 1}, episode_offset={"tmdb": 11}),
            ]
        )

        self.assertEqual([m.episode_offset for m in mappings], [0, 11])

    def test_an_offset_given_only_in_the_other_numbering_is_not_borrowed(self):
        (mapping,) = mappings_in([tv_entry(26209, season={"tmdb": 1}, episode_offset={"tvdb": 11})])

        self.assertEqual(mapping.episode_offset, 0)

    def test_a_series_keeps_the_two_ids_a_film_has_no_use_for(self):
        (mapping,) = mappings_in([tv_entry(26209, tvdb_id=72025, imdb_id=["tt0286390"])])

        self.assertEqual(mapping.ids["tvdb"], "72025")
        self.assertEqual(mapping.ids["imdb"], "tt0286390")

    def test_an_ambiguous_imdb_id_is_left_out_but_the_rest_is_kept(self):
        (mapping,) = mappings_in([tv_entry(26209, imdb_id=["tt0286390", "tt0303461"])])

        self.assertNotIn("imdb", mapping.ids)
        self.assertEqual(mapping.ids["mal"], "290")


class ReadingTheFileTests(SimpleTestCase):
    def test_anything_that_is_not_a_list_of_entries_is_refused(self):
        self.assertEqual(mappings_in(None), [])
        self.assertEqual(mappings_in([]), [])
        self.assertEqual(mappings_in(["not an entry", 42, None]), [])

    def test_an_entry_with_no_tmdb_id_at_all_is_passed_over(self):
        self.assertEqual(mappings_in([{"type": "TV", "mal_id": 290}]), [])

    def test_a_copy_on_disk_that_is_not_there_reads_as_nothing(self):
        self.assertIsNone(AnimeListsConnector().read("/nonexistent/anime-list.json"))
