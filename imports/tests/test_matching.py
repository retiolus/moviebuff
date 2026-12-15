"""Finding the title an imported entry names, and knowing when we are guessing."""

from unittest.mock import Mock, patch

import requests
from django.test import SimpleTestCase, TestCase

from connectors.anime_lists_connector import AnimeMapping
from connectors.tmdb_connector import TMDbConnector
from imports.matching import PEERS_ONLY, Matcher, normalise
from imports.sources import Entry
from moviebuff.catalogues import MOVIE, SOURCE_MAPPING, SOURCE_PEER, TV
from movies.models import Movie, MovieExternalId
from tv.models import TvEpisode, TvExternalId, TvSeason, TvShow

SHOW_DETAILS = {
    "id": 95479,
    "name": "Jujutsu Kaisen",
    "overview": "Curses.",
    "first_air_date": "2020-10-03",
    "poster_path": "/p.jpg",
    "seasons": [
        {"season_number": 1, "name": "Season 1", "episode_count": 24},
        {"season_number": 2, "name": "Season 2", "episode_count": 23},
    ],
    "external_ids": {"imdb_id": "tt12343534"},
}

SEASON_DETAILS = {
    "season_number": 2,
    "name": "Season 2",
    "episodes": [{"id": 900 + n, "episode_number": n, "name": f"E{n}"} for n in range(1, 24)],
}

MOVIE_DETAILS = {
    "id": 129,
    "title": "Spirited Away",
    "overview": "A girl in a bathhouse.",
    "release_date": "2001-07-20",
    "poster_path": "/sa.jpg",
}


def a_connector(**overrides):
    connector = Mock()
    connector.get_tv_details.return_value = SHOW_DETAILS
    connector.get_tv_season_details.return_value = SEASON_DETAILS
    connector.get_tv_episode_groups.return_value = []
    connector.get_movie_details.return_value = MOVIE_DETAILS
    connector.search_movie.return_value = []
    connector.search_tv.return_value = []
    connector.find_tmdb_id.return_value = None
    connector.find_episode.return_value = None
    for name, value in overrides.items():
        getattr(connector, name).return_value = value
    return connector


def movie_entry(title, year=None, **fields):
    return Entry(source_ref="x", kind=MOVIE, title=title, year=year, **fields)


def series_entry(title, **fields):
    return Entry(source_ref="x", kind=TV, title=title, **fields)


class NormaliseTests(SimpleTestCase):
    def test_case_accents_and_punctuation_do_not_tell_two_films_apart(self):
        self.assertEqual(
            normalise("Mission: Impossible – Dead Reckoning"),
            normalise("mission impossible dead reckoning"),
        )
        self.assertEqual(normalise("Amélie"), "amelie")
        self.assertEqual(normalise("GoodFellas"), "goodfellas")

    def test_digits_are_words_and_are_kept(self):
        self.assertEqual(normalise("Blade Runner 2049"), "blade runner 2049")


class KnownIdTests(TestCase):
    def test_a_films_number_resolves_without_asking_anything(self):
        movie = Movie.objects.create(tmdb_id=129, title="Spirited Away", overview="")
        MovieExternalId.objects.create(
            movie=movie, provider="mal", value="199", source=SOURCE_MAPPING
        )
        connector = a_connector()

        match = Matcher(connector=connector).match(
            movie_entry("Sen to Chihiro", ids={"mal": "199"})
        )

        self.assertEqual(match.movie, movie)
        self.assertTrue(match.certain)
        connector.search_movie.assert_not_called()

    def test_a_seasons_number_resolves_to_the_season_and_its_show(self):
        show = TvShow.objects.create(tmdb_id=95479, title="Jujutsu Kaisen")
        season = TvSeason.objects.create(show=show, season_number=2)
        TvExternalId.objects.create(
            season=season, provider="mal", value="51009", source=SOURCE_MAPPING
        )

        match = Matcher(connector=a_connector()).match(
            series_entry("Jujutsu Kaisen 2nd Season", ids={"mal": "51009"})
        )

        self.assertEqual(match.season, season)
        self.assertEqual(match.show, show)
        self.assertTrue(match.certain)

    def test_a_series_number_is_never_read_off_the_film_shelf(self):
        # 1396 is a series on TMDB and an unrelated film: the wrong shelf would file a viewing as
        # certain.
        Movie.objects.create(tmdb_id=1396, title="Some unrelated film", overview="")
        show = TvShow.objects.create(tmdb_id=1396, title="Breaking Bad")

        match = Matcher(connector=a_connector()).match(
            series_entry("Breaking Bad", ids={"tmdb": "1396"})
        )

        self.assertIsNone(match.movie)
        self.assertEqual(match.show, show)

    def test_a_films_number_is_never_read_off_the_series_shelf(self):
        TvShow.objects.create(tmdb_id=603, title="Some unrelated series")
        movie = Movie.objects.create(tmdb_id=603, title="The Matrix", overview="")

        match = Matcher(connector=a_connector()).match(
            movie_entry("The Matrix", ids={"tmdb": "603"})
        )

        self.assertIsNone(match.show)
        self.assertEqual(match.movie, movie)

    def test_a_tvdb_number_is_never_read_off_the_other_shelf(self):
        # TheTVDB numbers films and series in two overlapping spaces (Wikidata files the one, TMDB
        # the other).
        show = TvShow.objects.create(tmdb_id=1396, title="Breaking Bad")
        TvExternalId.objects.create(show=show, provider="tvdb", value="169", source="tmdb")
        movie = Movie.objects.create(tmdb_id=603, title="The Matrix", overview="")
        MovieExternalId.objects.create(
            movie=movie, provider="tvdb", value="81189", source="wikidata"
        )

        film = Matcher(connector=a_connector()).match(
            movie_entry("The Matrix", ids={"tvdb": "169"})
        )
        series = Matcher(connector=a_connector()).match(
            series_entry("Breaking Bad", ids={"tvdb": "81189"})
        )

        self.assertIsNone(film.show)
        self.assertIsNone(series.movie)

    def test_a_number_meaning_one_thing_on_both_shelves_is_asked_of_both(self):
        # An IMDb number is one space for both: a series filed as a film must keep its pairing.
        show = TvShow.objects.create(tmdb_id=1396, title="Breaking Bad")
        TvExternalId.objects.create(
            show=show, provider="imdb", value="tt0903747", source=SOURCE_MAPPING
        )

        match = Matcher(connector=a_connector()).match(
            movie_entry("Breaking Bad", ids={"imdb": "tt0903747"})
        )

        self.assertEqual(match.show, show)


class PeersPairingTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        cls.godfather = Movie.objects.create(tmdb_id=238, title="The Godfather", overview="")
        MovieExternalId.objects.create(
            movie=cls.godfather, provider="mal", value="199", source=SOURCE_PEER
        )

    def test_the_correspondence_table_is_asked_first_and_overrules_it(self):
        mapping = {"199": AnimeMapping(kind=MOVIE, tmdb_id=129, ids={"mal": "199"})}

        match = Matcher(connector=a_connector(), mapping=mapping).match(
            movie_entry("Sen to Chihiro no Kamikakushi", ids={"mal": "199"})
        )

        self.assertEqual((match.movie.tmdb_id, match.certain), (129, True))
        self.assertEqual(MovieExternalId.objects.get(provider="mal").movie.tmdb_id, 129)

    def test_with_nothing_better_it_is_offered_unticked_and_said(self):
        connector = a_connector()

        match = Matcher(connector=connector, mapping={}).match(
            movie_entry("Sen to Chihiro no Kamikakushi", ids={"mal": "199"})
        )

        self.assertEqual((match.movie, match.certain), (self.godfather, False))
        self.assertEqual(match.note, PEERS_ONLY)
        connector.search_movie.assert_not_called()

    def test_a_series_number_only_a_peer_paired_is_not_certain_either(self):
        show = TvShow.objects.create(tmdb_id=1396, title="Breaking Bad")
        TvExternalId.objects.create(show=show, provider="anidb", value="1", source=SOURCE_PEER)

        match = Matcher(connector=a_connector(), mapping={}).match(
            series_entry("Something else", ids={"anidb": "1"})
        )

        self.assertEqual((match.show, match.certain), (show, False))


class MappingTests(TestCase):
    def test_a_number_becomes_a_season_and_the_show_is_catalogued(self):
        mapping = {
            "51009": AnimeMapping(
                kind=TV,
                tmdb_id=95479,
                ids={"mal": "51009", "anidb": "17067"},
                season_number=2,
            )
        }

        match = Matcher(connector=a_connector(), mapping=mapping).match(
            series_entry("Jujutsu Kaisen 2nd Season", ids={"mal": "51009"})
        )

        self.assertTrue(match.certain)
        self.assertEqual(match.show.tmdb_id, 95479)
        self.assertEqual(match.season.season_number, 2)

    def test_the_pairing_it_gave_is_filed_so_the_next_import_is_free(self):
        mapping = {
            "51009": AnimeMapping(kind=TV, tmdb_id=95479, ids={"mal": "51009"}, season_number=2)
        }
        connector = a_connector()

        Matcher(connector=connector, mapping=mapping).match(
            series_entry("Jujutsu Kaisen 2nd Season", ids={"mal": "51009"})
        )
        connector.get_tv_details.reset_mock()
        match = Matcher(connector=connector, mapping={}).match(
            series_entry("Jujutsu Kaisen 2nd Season", ids={"mal": "51009"})
        )

        self.assertTrue(match.certain)
        self.assertEqual(match.season.season_number, 2)
        connector.get_tv_details.assert_not_called()

    def test_a_film_the_table_names_is_catalogued_as_a_film(self):
        mapping = {"199": AnimeMapping(kind=MOVIE, tmdb_id=129, ids={"mal": "199"})}

        match = Matcher(connector=a_connector(), mapping=mapping).match(
            movie_entry("Sen to Chihiro no Kamikakushi", ids={"mal": "199"})
        )

        self.assertTrue(match.certain)
        self.assertEqual(match.movie.tmdb_id, 129)
        self.assertEqual(match.movie.title, "Spirited Away")

    def test_a_season_tmdb_cannot_give_offers_the_series_unticked(self):
        mapping = {"1": AnimeMapping(kind=TV, tmdb_id=95479, ids={"mal": "1"}, season_number=9)}
        connector = a_connector()
        connector.get_tv_season_details.side_effect = requests.Timeout

        match = Matcher(connector=connector, mapping=mapping).match(
            series_entry("Something", ids={"mal": "1"})
        )

        self.assertEqual(match.show.tmdb_id, 95479)
        self.assertIsNone(match.season)
        self.assertFalse(match.certain)
        self.assertTrue(match.note)

    def test_a_film_the_table_files_under_a_series_is_used_but_not_trusted(self):
        # Cowboy Bebop's film is season 0 of the series: the pairing is used, and the member is
        # asked.
        mapping = {"5": AnimeMapping(kind=TV, tmdb_id=30991, ids={"mal": "5"}, season_number=0)}

        match = Matcher(connector=a_connector(), mapping=mapping).match(
            movie_entry("Cowboy Bebop: Tengoku no Tobira", ids={"mal": "5"})
        )

        self.assertEqual(match.show.tmdb_id, 30991)
        self.assertFalse(match.certain)
        self.assertIn("movie", str(match.note))

    def test_the_kinds_agreeing_is_what_makes_it_certain(self):
        mapping = {"5": AnimeMapping(kind=TV, tmdb_id=95479, ids={"mal": "5"}, season_number=2)}

        match = Matcher(connector=a_connector(), mapping=mapping).match(
            series_entry("Something 2nd Season", ids={"mal": "5"})
        )

        self.assertTrue(match.certain)
        self.assertEqual(match.note, "")

    def test_where_a_cour_starts_in_its_season_is_carried(self):
        mapping = {
            "48569": AnimeMapping(
                kind=TV,
                tmdb_id=95479,
                ids={"mal": "48569"},
                season_number=2,
                episode_offset=11,
            )
        }

        match = Matcher(connector=a_connector(), mapping=mapping).match(
            series_entry("86 Part 2", ids={"mal": "48569"})
        )

        self.assertEqual(match.episode_offset, 11)

    def test_where_a_cour_starts_is_still_known_when_the_next_import_finds_it_filed(self):
        mapping = {
            "48569": AnimeMapping(
                kind=TV,
                tmdb_id=95479,
                ids={"mal": "48569"},
                season_number=2,
                episode_offset=11,
            )
        }
        entry = series_entry("86 Part 2", ids={"mal": "48569"})
        Matcher(connector=a_connector(), mapping=mapping).match(entry)

        again = Matcher(connector=a_connector(), mapping=mapping).match(entry)

        self.assertTrue(again.certain)
        self.assertEqual((again.season.season_number, again.episode_offset), (2, 11))

    def test_a_pairing_the_kinds_disagree_about_is_used_but_not_filed(self):
        mapping = {"43": AnimeMapping(kind=TV, tmdb_id=95479, ids={"mal": "43"}, season_number=0)}

        match = Matcher(connector=a_connector(), mapping=mapping).match(
            movie_entry("Koukaku Kidoutai", ids={"mal": "43"})
        )

        self.assertEqual(match.show.tmdb_id, 95479)
        self.assertFalse(TvExternalId.objects.filter(provider="mal", value="43").exists())

    def test_a_number_the_table_does_not_know_falls_through_to_the_title(self):
        connector = a_connector(
            search_tv=[{"id": 95479, "name": "Jujutsu Kaisen", "first_air_date": "2020"}]
        )

        match = Matcher(connector=connector, mapping={}).match(
            series_entry("Jujutsu Kaisen", ids={"mal": "404404"})
        )

        self.assertEqual(match.show.tmdb_id, 95479)
        connector.search_tv.assert_called()


class TmdbFindTests(TestCase):
    def test_a_series_known_by_its_tvdb_number_is_asked_of_tmdb_and_certain(self):
        connector = a_connector(find_tmdb_id=95479)

        match = Matcher(connector=connector).match(
            series_entry("Jujutsu Kaisen", ids={"tvdb": "377543"})
        )

        self.assertTrue(match.certain)
        self.assertEqual(match.show.tmdb_id, 95479)
        connector.find_tmdb_id.assert_called_once_with("377543", "tvdb_id", is_movie=False)
        connector.search_tv.assert_not_called()

    def test_a_film_is_asked_by_its_imdb_number_and_never_by_tvdbs(self):
        connector = a_connector(find_tmdb_id=129)

        match = Matcher(connector=connector).match(
            movie_entry("Spirited Away", ids={"tvdb": "169", "imdb": "tt0245429"})
        )

        self.assertEqual(match.movie.tmdb_id, 129)
        connector.find_tmdb_id.assert_called_once_with("tt0245429", "imdb_id", is_movie=True)

    def test_a_film_known_only_by_its_tvdb_number_is_not_asked_by_it(self):
        connector = a_connector()

        Matcher(connector=connector).match(movie_entry("The Matrix", ids={"tvdb": "169"}))

        connector.find_tmdb_id.assert_not_called()

    def test_a_film_found_by_its_imdb_number_is_filed_so_the_next_import_is_free(self):
        connector = a_connector(
            find_tmdb_id=129, get_movie_details={**MOVIE_DETAILS, "imdb_id": "tt0245429"}
        )
        entry = movie_entry("Spirited Away", ids={"imdb": "tt0245429"})
        Matcher(connector=connector).match(entry)
        connector.find_tmdb_id.reset_mock()

        match = Matcher(connector=connector).match(entry)

        self.assertEqual(match.movie.tmdb_id, 129)
        connector.find_tmdb_id.assert_not_called()

    def test_a_number_tmdb_does_not_keep_falls_through_to_the_title(self):
        connector = a_connector(
            search_tv=[{"id": 95479, "name": "Jujutsu Kaisen", "first_air_date": "2020-10-03"}]
        )

        match = Matcher(connector=connector).match(
            series_entry("Jujutsu Kaisen", ids={"tvdb": "1"})
        )

        self.assertEqual(match.show.tmdb_id, 95479)

    def test_tmdb_being_out_falls_through_rather_than_raising(self):
        connector = a_connector()
        connector.find_tmdb_id.side_effect = requests.ConnectionError

        match = Matcher(connector=connector).match(series_entry("Nothing", ids={"tvdb": "1"}))

        self.assertFalse(match.found)


def episode_entry(title, imdb):
    return series_entry(
        title, ids={"imdb": imdb}, episodes_watched=1, episode_numbers=(1,), lone_episode=True
    )


class LoneEpisodeTests(TestCase):
    def test_tmdb_places_it_on_its_season_at_its_own_episode_and_it_is_filed(self):
        connector = a_connector(find_episode=(95479, 2, 5))
        entry = episode_entry("Jujutsu Kaisen: Hidden Inventory", "tt2301451")

        match = Matcher(connector=connector).match(entry)

        self.assertTrue(match.certain)
        self.assertEqual((match.show.tmdb_id, match.season.season_number), (95479, 2))
        self.assertEqual(match.episode_offset, 4)
        connector.find_episode.assert_called_once_with("tt2301451", "imdb_id")
        connector.find_episode.reset_mock()
        again = Matcher(connector=connector).match(entry)
        self.assertEqual((again.season, again.episode_offset), (match.season, 4))
        connector.find_episode.assert_not_called()

    def test_its_title_is_never_searched_for(self):
        connector = a_connector(
            search_tv=[{"id": 1396, "name": "Breaking Bad", "first_air_date": "2008-01-20"}]
        )

        match = Matcher(connector=connector).match(
            episode_entry("Breaking Bad: Ozymandias", "tt2301451")
        )

        self.assertFalse(match.found)
        self.assertTrue(match.note)
        connector.search_tv.assert_not_called()
        connector.search_movie.assert_not_called()

    def test_tmdb_being_out_is_said_rather_than_raised(self):
        connector = a_connector()
        connector.find_episode.side_effect = requests.ConnectionError

        match = Matcher(connector=connector).match(episode_entry("Nothing: Nobody", "tt1"))

        self.assertFalse(match.found)
        self.assertIn("could not be reached", str(match.note))

    def test_a_pairing_only_a_peer_made_is_offered_unticked(self):
        show = TvShow.objects.create(tmdb_id=1396, title="Breaking Bad")
        season = TvSeason.objects.create(show=show, season_number=5)
        episode = TvEpisode.objects.create(season=season, episode_number=14)
        TvExternalId.objects.create(
            episode=episode, provider="imdb", value="tt2301451", source=SOURCE_PEER
        )

        match = Matcher(connector=a_connector()).match(
            episode_entry("Breaking Bad: Ozymandias", "tt2301451")
        )

        self.assertEqual((match.season, match.episode_offset), (season, 13))
        self.assertFalse(match.certain)

    def test_a_series_row_with_one_episode_and_no_season_is_not_a_lone_episode(self):
        # An anime counted by cour, as MyAnimeList or Simkl read one: no season, episodes numbered
        # from one.
        connector = a_connector(
            search_tv=[{"id": 95479, "name": "Jujutsu Kaisen", "first_air_date": "2020-10-03"}]
        )

        match = Matcher(connector=connector).match(
            series_entry("Jujutsu Kaisen", ids={"imdb": "tt12343534"}, episodes_watched=1,
                         episode_numbers=(1,))
        )  # fmt: skip

        self.assertEqual(match.show.tmdb_id, 95479)
        connector.find_episode.assert_not_called()

    def test_tmdb_being_out_still_offers_a_peers_pairing(self):
        show = TvShow.objects.create(tmdb_id=1396, title="Breaking Bad")
        season = TvSeason.objects.create(show=show, season_number=5)
        episode = TvEpisode.objects.create(season=season, episode_number=14)
        TvExternalId.objects.create(
            episode=episode, provider="imdb", value="tt2301451", source=SOURCE_PEER
        )
        connector = a_connector()
        connector.find_episode.side_effect = requests.ConnectionError

        match = Matcher(connector=connector).match(
            episode_entry("Breaking Bad: Ozymandias", "tt2301451")
        )

        self.assertEqual(match.season, season)
        self.assertFalse(match.certain)

    def test_an_episode_numbered_zero_lands_on_itself(self):
        show = TvShow.objects.create(tmdb_id=1396, title="Breaking Bad")
        season = TvSeason.objects.create(show=show, season_number=1)
        for number in (0, 1):
            TvEpisode.objects.create(season=season, episode_number=number)
        TvExternalId.objects.create(
            episode=season.episodes.get(episode_number=0),
            provider="imdb",
            value="tt1",
            source="tmdb",
        )

        match = Matcher(connector=a_connector()).match(
            series_entry(
                "BB: Prologue", ids={"imdb": "tt1"}, episodes_watched=1, episode_numbers=(0,)
            )
        )

        self.assertEqual((match.season, match.episode_offset), (season, 0))


class TitleSearchTests(TestCase):
    def test_one_exact_title_in_the_right_year_is_as_good_as_an_identifier(self):
        connector = a_connector(
            search_movie=[{"id": 129, "title": "Spirited Away", "release_date": "2001-07-20"}]
        )

        match = Matcher(connector=connector).match(movie_entry("Spirited Away", 2001))

        self.assertTrue(match.certain)
        self.assertEqual(match.movie.tmdb_id, 129)
        connector.search_movie.assert_called_once_with("Spirited Away", year=2001, adult=False)

    def test_a_title_matching_only_in_the_original_language_still_counts(self):
        connector = a_connector(
            search_movie=[{"id": 129, "title": "Spirited Away", "original_title": "Sen to Chihiro"}]
        )

        match = Matcher(connector=connector).match(movie_entry("Sen to Chihiro", 2001))

        self.assertTrue(match.certain)

    def test_two_titles_matching_exactly_are_ticked_only_when_one_is_far_better_known(self):
        cases = [
            (
                "unknown both",
                "Heat",
                1995,
                [(1, "1995-12-15", None), (2, "1995-01-01", None)],
                1,
                False,
            ),
            ("close", "Heat", 1995, [(1, "1995-12-15", 900), (2, "1995-01-01", 200)], 1, False),
            ("both obscure", "Heat", 1995, [(1, "1995-12-15", 40), (2, "1995-01-01", 0)], 1, False),
            (
                "a short beside it",
                "Aladdin",
                1992,
                [
                    (812, "1992-11-25", 12459),
                    (343693, "1992-04-27", 69),
                    (357528, "1992-11-16", 15),
                ],
                812,
                True,
            ),
            (
                "ranked second",
                "Arrival",
                2016,
                [(472349, "2016-05-25", 9), (329865, "2016-11-10", 20326)],
                329865,
                True,
            ),
            (
                "a later release",
                "Heat",
                1995,
                [(2, "1995-01-01", 150), (1, "1996-01-01", 3000)],
                2,
                False,
            ),
            (
                "released after its festival year",
                "Split",
                2016,
                [(2, "2016-09-26", 59), (1, "2017-01-19", 18914)],
                1,
                True,
            ),
        ]
        for label, title, year, found, expected, certain in cases:
            with self.subTest(label):
                connector = a_connector(
                    search_movie=[
                        {"id": tmdb_id, "title": title, "release_date": day, "vote_count": votes}
                        for tmdb_id, day, votes in found
                    ]
                )

                match = Matcher(connector=connector).match(movie_entry(title, year))

                self.assertEqual(match.movie.tmdb_id, expected)
                self.assertEqual(match.certain, certain)
                self.assertEqual(not match.note, certain)

    @patch("connectors.tmdb_connector.tmdb")
    def test_a_title_tmdb_flags_adult_is_never_a_candidate(self, tmdb):
        found = [
            {"id": 1, "title": "White Lily", "release_date": "2016-01-01", "adult": True},
            {"id": 2, "title": "White Lily", "release_date": "2016-02-27", "adult": False},
        ]
        tmdb.Search.return_value.movie.return_value = {"results": found, "total_results": 2}
        tmdb.Movies.return_value.info.return_value = {"id": 2, "title": "White Lily"}

        match = Matcher(connector=TMDbConnector(api_key="k")).match(movie_entry("White Lily", 2016))

        self.assertTrue(match.certain)
        self.assertEqual(match.movie.tmdb_id, 2)

    def test_nothing_matching_exactly_offers_the_closest_unticked(self):
        connector = a_connector(
            search_movie=[{"id": 7, "title": "Heat Wave", "release_date": "1995-06-01"}]
        )

        match = Matcher(connector=connector).match(movie_entry("Heat", 1995))

        self.assertFalse(match.certain)
        self.assertEqual(match.movie.tmdb_id, 7)

    def test_the_year_decides_between_films_of_one_title(self):
        # TMDB's year counts any release that year, a reissue included, and ranks
        # the famous original first.
        cases = [
            (
                "remake",
                "Halloween",
                2018,
                [("Halloween", 948, "1978-10-24"), ("Halloween", 424139, "2018-10-18")],
                424139,
                True,
            ),
            ("festival year", "Split", 2016, [("Split", 381288, "2017-01-19")], 381288, True),
            ("two years on", "Begotten", 1989, [("Begotten", 1483, "1991-06-01")], 1483, True),
            ("years later", "Larry", 2023, [("Larry", 1169350, "2026-02-01")], 1169350, False),
            ("a year earlier", "Mother", 2026, [("Mother", 1292123, "2025-09-01")], 1292123, False),
            ("only older", "The Thing", 2011, [("The Thing", 1091, "1982-06-25")], None, False),
            (
                "closest older",
                "The King",
                2023,
                [("The Lion King", 8587, "1994-06-15")],
                None,
                False,
            ),
        ]
        for label, title, year, found, expected, certain in cases:
            with self.subTest(label):
                connector = a_connector(
                    search_movie=[
                        {"id": tmdb_id, "title": name, "release_date": day}
                        for name, tmdb_id, day in found
                    ]
                )

                match = Matcher(connector=connector).match(movie_entry(title, year))

                self.assertEqual(match.movie.tmdb_id if match.movie else None, expected)
                self.assertEqual(match.certain, certain)
                if expected and not certain:
                    dated = found[0][2][:4]
                    self.assertEqual(str(match.note), f"TMDB dates this title {dated}, not {year}.")

    def test_a_title_below_the_first_few_results_is_found(self):
        others = [
            {"id": n, "title": f"The Hunger Games {n}", "release_date": "2023-11-15"}
            for n in range(1, 10)
        ]
        hunger = {"id": 1071806, "title": "Hunger", "release_date": "2023-04-08"}
        connector = a_connector(search_movie=[*others, hunger])

        match = Matcher(connector=connector).match(movie_entry("Hunger", 2023))

        self.assertEqual(match.movie.tmdb_id, 1071806)
        self.assertTrue(match.certain)

    def test_a_series_of_that_name_is_taken_only_within_a_year_of_the_film(self):
        for aired, expected in (("2004-03-12", ("tv", 65876)), ("2005-03-12", ("movie", 1584))):
            with self.subTest(aired):
                connector = a_connector(
                    search_movie=[
                        {"id": 1584, "title": "The School of Rock", "release_date": "2003-10-03"}
                    ],
                    search_tv=[{"id": 65876, "name": "School of Rock", "first_air_date": aired}],
                )

                match = Matcher(connector=connector).match(movie_entry("School of Rock", 2003))

                found = (
                    ("movie", match.movie.tmdb_id) if match.movie else ("tv", match.show.tmdb_id)
                )
                self.assertEqual(found, expected)
                self.assertFalse(match.certain)

    def test_a_title_with_no_year_is_certain_only_as_its_one_exact_match(self):
        cases = (
            ("alone", [{"id": 129, "title": "Spirited Away"}], True),
            (
                "a remake",
                [
                    {"id": 129, "title": "Spirited Away", "release_date": "2001-07-20"},
                    {"id": 130, "title": "Spirited Away", "release_date": "2027-01-01"},
                ],
                False,
            ),
        )
        for label, found, certain in cases:
            with self.subTest(label):
                connector = a_connector(search_movie=found)

                match = Matcher(connector=connector).match(movie_entry("Spirited Away"))

                self.assertEqual(match.movie.tmdb_id, 129)
                self.assertEqual(match.certain, certain)
                self.assertEqual(bool(match.note), not certain)
                connector.search_tv.assert_not_called()

    def test_the_year_is_dropped_when_it_finds_nothing_at_all(self):
        connector = a_connector()
        connector.search_movie.side_effect = [
            [],
            [{"id": 129, "title": "Spirited Away", "release_date": "2002-09-20"}],
        ]

        match = Matcher(connector=connector).match(movie_entry("Spirited Away", 2001))

        self.assertEqual(match.movie.tmdb_id, 129)
        self.assertEqual(connector.search_movie.call_count, 2)

    def test_a_title_tmdb_knows_nothing_about_is_found_by_nobody(self):
        match = Matcher(connector=a_connector()).match(movie_entry("Zzzzz", 1899))

        self.assertFalse(match.found)
        self.assertTrue(match.note)

    def test_tmdb_being_out_is_said_rather_than_raised(self):
        connector = a_connector()
        connector.search_movie.side_effect = requests.Timeout

        match = Matcher(connector=connector).match(movie_entry("Heat", 1995))

        self.assertFalse(match.found)
        self.assertTrue(match.note)


class CrossKindTests(TestCase):
    def test_the_kind_the_source_gave_is_asked_first_and_believed(self):
        connector = a_connector(
            search_movie=[{"id": 129, "title": "Spirited Away", "release_date": "2001-07-20"}],
            search_tv=[{"id": 95479, "name": "Spirited Away", "first_air_date": "2001-01-01"}],
        )

        match = Matcher(connector=connector).match(movie_entry("Spirited Away", 2001))

        self.assertEqual(match.movie.tmdb_id, 129)
        self.assertTrue(match.certain)
        connector.search_tv.assert_not_called()

    def test_a_film_that_is_only_a_series_is_ticked_only_if_alone_and_of_its_year(self):
        chernobyl = {"id": 95479, "name": "Chernobyl", "first_air_date": "2019-05-06"}
        namesake = {"id": 95480, "name": "Chernobyl", "first_air_date": "2019-01-01"}
        for series, certain in (
            ([chernobyl], True),
            ([{**chernobyl, "first_air_date": "2020-05-06"}], False),
            ([chernobyl, namesake], False),
        ):
            with self.subTest(series=series):
                connector = a_connector(search_tv=series)

                match = Matcher(connector=connector).match(movie_entry("Chernobyl", 2019))

                self.assertEqual(match.show.tmdb_id, 95479)
                self.assertIsNone(match.movie)
                self.assertEqual(match.certain, certain)
                self.assertEqual("series" in str(match.note), not certain)

    def test_a_series_that_is_only_a_film_is_found_the_same_way(self):
        connector = a_connector(
            search_movie=[{"id": 129, "title": "Spirited Away", "release_date": "2001-07-20"}]
        )

        match = Matcher(connector=connector).match(series_entry("Spirited Away", year=2001))

        self.assertEqual(match.movie.tmdb_id, 129)
        self.assertFalse(match.certain)
        self.assertIn("movie", str(match.note))

    def test_neither_catalogue_answering_is_still_nothing_found(self):
        match = Matcher(connector=a_connector()).match(movie_entry("Zzzzz", 1899))

        self.assertFalse(match.found)
        self.assertEqual(str(match.note), "Nothing on TMDB answers to this title.")

    def test_a_year_that_found_nothing_is_dropped_but_said(self):
        # A title matching exactly in an unchecked year must not arrive ticked.
        connector = a_connector()
        connector.search_movie.side_effect = [
            [],
            [{"id": 601234, "title": "Adolescence", "release_date": "2027-11-02"}],
        ]

        match = Matcher(connector=connector).match(movie_entry("Adolescence", 2025))

        self.assertEqual(match.movie.tmdb_id, 601234)
        self.assertFalse(match.certain)
        self.assertIn("2025", str(match.note))

    def test_a_film_of_that_name_from_another_year_gives_way_to_the_series(self):
        film = {"id": 601234, "title": "Adolescence"}
        for label, by_year, by_title, certain in (
            ("older", [{**film, "release_date": "2018-11-02"}], None, True),
            ("later", [], {**film, "release_date": "2028-11-02"}, True),
            ("festival year", [], {**film, "release_date": "2026-01-20"}, False),
            ("a year before", [], {**film, "release_date": "2024-06-01"}, False),
        ):
            with self.subTest(label):
                connector = a_connector(
                    search_tv=[
                        {"id": 249042, "name": "Adolescence", "first_air_date": "2025-03-13"}
                    ]
                )
                connector.search_movie.side_effect = [by_year, [by_title or by_year[0]]]

                match = Matcher(connector=connector).match(movie_entry("Adolescence", 2025))

                self.assertIsNone(match.movie)
                self.assertEqual(match.show.tmdb_id, 249042)
                self.assertEqual(match.certain, certain)


class SeasonOfASeriesTests(TestCase):
    def test_a_seasons_row_lands_on_the_season_its_numbers_and_figure_name(self):
        connector = a_connector()

        match = Matcher(connector=connector).match(
            series_entry(
                "Jujutsu Kaisen",
                ids={"tmdb": "95479"},
                season_number=2,
                episodes_watched=3,
                episodes_total=23,
            )
        )

        self.assertEqual(match.show.tmdb_id, 95479)
        self.assertEqual(match.season.season_number, 2)
        self.assertTrue(match.certain)
        self.assertEqual(match.episode_offset, 0)

    def test_a_season_tmdb_does_not_hold_is_left_for_the_member_to_settle(self):
        connector = a_connector()
        connector.get_tv_season_details.side_effect = requests.HTTPError(
            response=Mock(status_code=404)
        )

        match = Matcher(connector=connector).match(
            series_entry("Jujutsu Kaisen", ids={"tmdb": "95479"}, season_number=7)
        )

        self.assertEqual(match.show.tmdb_id, 95479)
        self.assertIsNone(match.season)
        # Found, not acted on: the count belongs to a season this catalogue cannot open.
        self.assertFalse(match.certain)
        self.assertIn("season", str(match.note))

    def test_a_series_row_naming_no_season_is_left_on_the_series(self):
        match = Matcher(connector=a_connector()).match(
            series_entry("Jujutsu Kaisen", ids={"tmdb": "95479"})
        )

        self.assertEqual(match.show.tmdb_id, 95479)
        self.assertIsNone(match.season)
        self.assertTrue(match.certain)
