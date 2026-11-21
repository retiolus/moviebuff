"""A media server's season and episode numbers, crossed onto TMDB's.

The groups below keep the shapes TMDB publishes for real series, because the traps
are in the shapes: The Apothecary Diaries also has a "Cours" group whose third part
would put S03E05 on S01E29, Jujutsu Kaisen has two groups named "Seasons" of which
one is cut differently, and Dragon Ball's "DVD Seasons" numbers a season its own way.
"""

from unittest.mock import Mock, patch

from django.test import TestCase
from requests import ConnectionError as RequestsConnectionError
from requests import HTTPError

from tv.models import TMDB_SEASONS, TvEpisode, TvSeason, TvShow, TvSourceNumbering
from tv.numbering import episode_at, stretch_at
from tv.services.catalogue import TmdbUnreachable


def status(code):
    return HTTPError(str(code), response=Mock(status_code=code))


def episode_id(season, number):
    return season * 100000 + number


def a_part(name, order, canonical_season, first, count):
    """One part of a group: ``count`` TMDB episodes of a season, from ``first``."""
    return {
        "name": name,
        "order": order,
        "episodes": [
            {
                "order": position,
                "season_number": canonical_season,
                "episode_number": first + position,
                "id": episode_id(canonical_season, first + position),
            }
            for position in range(count)
        ],
    }


def a_group(group_id, name, *parts):
    return {"id": group_id, "name": name, "parts": list(parts)}


APOTHECARY_SEASONS = a_group(
    "seasons",
    "Seasons",
    a_part("Season 1", 1, 1, 1, 24),
    a_part("Season 2", 2, 1, 25, 24),
    a_part("Specials", 0, 0, 1, 50),
    a_part("Season 3", 3, 1, 49, 12),
)
APOTHECARY_COURS = a_group(
    "cours",
    "Cours",
    a_part("Cour 1", 1, 1, 1, 12),
    a_part("Cour 2", 2, 1, 13, 12),
    a_part("Cour 3", 3, 1, 25, 12),
    a_part("Cour 4", 4, 1, 37, 12),
)


class FakeTmdb:
    """The three things TMDB says about a series, and which of them it was asked."""

    def __init__(
        self,
        seasons,
        groups=(),
        *,
        unreadable=(),
        down_seasons=(),
        listing_down=False,
        listing_gone=False,
    ):
        self.seasons = seasons
        self.groups = list(groups)
        self.unreadable = unreadable
        self.down_seasons = down_seasons
        self.listing_down = listing_down
        self.listing_gone = listing_gone
        self.group_reads = []
        self.listings = 0

    def get_tv_season_details(self, tv_id, season_number, append=None, language=None):
        if season_number in self.down_seasons:
            raise status(503)
        if season_number not in self.seasons:
            raise status(404)
        return {
            "name": f"Season {season_number}",
            "overview": "",
            "episodes": [
                {
                    "id": episode_id(season_number, number),
                    "episode_number": number,
                    "name": f"Episode {number}",
                    "air_date": "2026-01-01",
                }
                for number in range(1, self.seasons[season_number] + 1)
            ],
        }

    def get_tv_episode_groups(self, tv_id):
        self.listings += 1
        if self.listing_down:
            raise RequestsConnectionError("down")
        if self.listing_gone:
            raise status(404)
        return [{"id": group["id"], "name": group["name"]} for group in self.groups]

    def get_tv_episode_group(self, group_id):
        self.group_reads.append(group_id)
        if group_id in self.unreadable:
            raise status(503)
        group = next(g for g in self.groups if g["id"] == group_id)
        return {"id": group_id, "name": group["name"], "groups": group["parts"]}


class EpisodeAtTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        cls.show = TvShow.objects.create(tmdb_id=220542, title="The Apothecary Diaries")

    def at(self, tmdb, season, episode):
        return episode_at(
            show=self.show, season_number=season, episode_number=episode, connector=tmdb
        )

    def assertLandsOn(self, found, season, number):
        self.assertIsNotNone(found)
        self.assertEqual((found.season.season_number, found.episode_number), (season, number))

    def test_a_season_tmdb_does_not_have_is_crossed_by_its_seasons_group(self):
        tmdb = FakeTmdb({1: 60}, [APOTHECARY_SEASONS, APOTHECARY_COURS])

        self.assertLandsOn(self.at(tmdb, 3, 5), 1, 53)
        self.assertLandsOn(self.at(tmdb, 3, 4), 1, 52)
        self.assertLandsOn(self.at(tmdb, 2, 1), 1, 25)

    def test_a_group_with_another_name_is_not_read_even_if_its_parts_say_season(self):
        # What Dragon Ball's "DVD Seasons" and Friends' "Original" look like: parts
        # called Season N, cut for an edition. Neither is what a file's number means.
        tmdb = FakeTmdb(
            {1: 60},
            [
                a_group(
                    "dvd",
                    "DVD Seasons",
                    a_part("Season 1", 1, 1, 1, 18),
                    a_part("Season 2", 2, 1, 19, 30),
                    a_part("Season 3", 3, 1, 49, 12),
                )
            ],
        )

        self.assertIsNone(self.at(tmdb, 3, 5))
        self.assertEqual(tmdb.group_reads, [])

    def test_a_group_named_seasons_but_cut_otherwise_has_no_say(self):
        # Jujutsu Kaisen's second "Seasons" group, with its "Season 3: Part 1".
        tmdb = FakeTmdb(
            {1: 60},
            [
                a_group(
                    "other",
                    "Seasons",
                    a_part("Season 1", 1, 1, 1, 24),
                    a_part("Season 2", 2, 1, 25, 23),
                    a_part("Season 3: Part 1", 3, 1, 1, 12),
                ),
                APOTHECARY_SEASONS,
            ],
        )

        self.assertLandsOn(self.at(tmdb, 3, 5), 1, 53)

    def test_two_seasons_groups_that_disagree_place_nothing(self):
        tmdb = FakeTmdb(
            {1: 60},
            [
                APOTHECARY_SEASONS,
                a_group(
                    "other",
                    "Seasons",
                    a_part("Season 1", 1, 1, 1, 12),
                    a_part("Season 2", 2, 1, 13, 12),
                    a_part("Season 3", 3, 1, 25, 12),
                ),
            ],
        )

        self.assertIsNone(self.at(tmdb, 3, 5))
        self.assertFalse(TvSourceNumbering.objects.exists())

    def test_a_group_that_stops_short_of_the_slot_is_not_a_disagreement(self):
        tmdb = FakeTmdb(
            {1: 60},
            [
                APOTHECARY_SEASONS,
                a_group(
                    "older",
                    "Seasons",
                    a_part("Season 1", 1, 1, 1, 24),
                    a_part("Season 2", 2, 1, 25, 24),
                ),
            ],
        )

        self.assertLandsOn(self.at(tmdb, 3, 5), 1, 53)

    def test_a_cut_that_differs_anywhere_is_believed_nowhere(self):
        # The shorter group stops at season 2, and what it says there is enough to
        # show the two are not the same seasons.
        tmdb = FakeTmdb(
            {1: 60},
            [
                APOTHECARY_SEASONS,
                a_group(
                    "other",
                    "Seasons",
                    a_part("Season 1", 1, 1, 1, 12),
                    a_part("Season 2", 2, 1, 13, 12),
                ),
            ],
        )

        self.assertIsNone(self.at(tmdb, 3, 5))

    def test_one_group_left_unread_is_asked_again_rather_than_answered(self):
        # It might have been the one that disagreed.
        tmdb = FakeTmdb(
            {1: 60},
            [APOTHECARY_SEASONS, a_group("down", "Seasons", a_part("Season 1", 1, 1, 1, 24))],
            unreadable={"down"},
        )

        with self.assertRaises(TmdbUnreachable):
            self.at(tmdb, 3, 5)
        self.assertFalse(TvSourceNumbering.objects.exists())

    def test_a_list_of_groups_left_unread_is_asked_again(self):
        tmdb = FakeTmdb({1: 60}, [APOTHECARY_SEASONS], listing_down=True)

        with self.assertRaises(TmdbUnreachable):
            self.at(tmdb, 3, 5)

    def test_a_season_tmdb_failed_to_serve_is_not_a_season_it_lacks(self):
        # Black Clover's S02E05 is TMDB's own while TMDB is up, and a 503 on that
        # season must not send it to S01E56 for one evening.
        tmdb = FakeTmdb({1: 60, 2: 26}, [APOTHECARY_SEASONS], down_seasons={2})

        with self.assertRaises(TmdbUnreachable):
            self.at(tmdb, 2, 5)
        self.assertEqual(tmdb.listings, 0)

    def test_a_series_with_no_seasons_group_stays_unplaced(self):
        # One Piece: S22E08 here, E1096 of the same season there, and no group
        # saying so. Nothing is worked out from the counts.
        tmdb = FakeTmdb({1: 60}, [APOTHECARY_COURS])

        self.assertIsNone(self.at(tmdb, 3, 5))

    def test_a_numbered_episode_is_never_landed_on_a_special(self):
        tmdb = FakeTmdb(
            {0: 5, 4: 23},
            [
                a_group(
                    "seasons",
                    "Seasons",
                    a_part("Season 1", 1, 4, 1, 23),
                    a_part("Season 2", 2, 0, 1, 1),
                )
            ],
        )

        self.assertIsNone(self.at(tmdb, 2, 1))

    def test_a_gap_in_a_part_makes_the_whole_group_unreadable(self):
        part = a_part("Season 3", 3, 1, 49, 12)
        del part["episodes"][2]
        tmdb = FakeTmdb(
            {1: 60},
            [
                a_group(
                    "seasons",
                    "Seasons",
                    a_part("Season 1", 1, 1, 1, 24),
                    a_part("Season 2", 2, 1, 25, 24),
                    part,
                )
            ],
        )

        self.assertIsNone(self.at(tmdb, 3, 5))

    def test_a_missing_season_makes_the_whole_group_unreadable(self):
        tmdb = FakeTmdb(
            {1: 60},
            [
                a_group(
                    "s",
                    "Seasons",
                    a_part("Season 1", 1, 1, 1, 24),
                    a_part("Season 3", 3, 1, 49, 12),
                )
            ],
        )

        self.assertIsNone(self.at(tmdb, 3, 5))

    def test_a_number_now_on_another_episode_places_nothing(self):
        season = TvSeason.objects.create(
            show=self.show, season_number=1, episode_count=60, translations={}
        )
        for number in range(1, 61):
            # Catalogued before TMDB moved them along by one.
            TvEpisode.objects.create(
                season=season, episode_number=number, tmdb_episode_id=episode_id(9, number)
            )
        tmdb = FakeTmdb({}, [APOTHECARY_SEASONS])

        self.assertIsNone(self.at(tmdb, 3, 5))
        self.assertFalse(TvSourceNumbering.objects.exists())

    def test_tmdbs_own_numbering_answers_first_and_costs_no_group(self):
        tmdb = FakeTmdb({1: 60, 2: 12}, [APOTHECARY_SEASONS])

        self.assertLandsOn(self.at(tmdb, 2, 1), 2, 1)
        self.assertEqual(tmdb.listings, 0)

    def test_a_crossing_found_outranks_tmdb_adding_that_season_afterwards(self):
        # Or a viewing logged on S01E53 could not be taken back, and watching the
        # same file again would log a different episode.
        tmdb = FakeTmdb({1: 60}, [APOTHECARY_SEASONS])
        first = self.at(tmdb, 3, 5)

        tmdb.seasons = {1: 60, 3: 12}

        self.assertEqual(self.at(tmdb, 3, 5), first)

    def test_a_crossing_found_costs_no_call_at_all_afterwards(self):
        tmdb = FakeTmdb({1: 60}, [APOTHECARY_SEASONS])
        first = self.at(tmdb, 3, 5)

        self.assertEqual(self.at(None, 3, 5), first)

    def test_a_crossing_found_is_kept_and_survives_the_group_being_edited(self):
        # So the event taking a viewing back finds the episode the log landed on.
        tmdb = FakeTmdb({1: 60}, [APOTHECARY_SEASONS])
        first = self.at(tmdb, 3, 5)

        tmdb.groups = [
            a_group(
                "seasons",
                "Seasons",
                a_part("Season 1", 1, 1, 1, 12),
                a_part("Season 2", 2, 1, 13, 12),
                a_part("Season 3", 3, 1, 25, 12),
            )
        ]
        tmdb.listings = 0

        self.assertEqual(self.at(tmdb, 3, 5), first)
        self.assertEqual(tmdb.listings, 0)
        row = TvSourceNumbering.objects.get()
        self.assertEqual(row.ordering_scheme, TMDB_SEASONS)
        self.assertEqual((row.season_number, row.episode_number), (3, 5))

    def test_a_group_contradicting_what_is_remembered_places_nothing_and_moves_nothing(self):
        # Moving the row would leave a viewing logged as S03E05 unreachable.
        tmdb = FakeTmdb({1: 60}, [APOTHECARY_SEASONS])
        first = self.at(tmdb, 3, 5)
        tmdb.groups = [
            a_group(
                "seasons",
                "Seasons",
                a_part("Season 1", 1, 1, 1, 24),
                a_part("Season 2", 2, 1, 25, 24),
                a_part("Season 3", 3, 1, 48, 12),
            )
        ]

        self.assertIsNone(self.at(tmdb, 3, 6))
        self.assertEqual(self.at(tmdb, 3, 5), first)

    def test_a_series_gone_from_tmdb_is_a_no_rather_than_an_outage(self):
        tmdb = FakeTmdb({1: 60}, listing_gone=True)

        self.assertIsNone(self.at(tmdb, 3, 5))

    def test_a_season_that_could_not_be_read_again_is_asked_again(self):
        season = TvSeason.objects.create(
            show=self.show, season_number=1, episode_count=1, translations={}, credits_read=True
        )
        TvEpisode.objects.create(season=season, episode_number=1, tmdb_episode_id=episode_id(1, 1))
        tmdb = FakeTmdb({1: 60})

        with (
            patch("tv.numbering.refresh_season_episodes", return_value=None),
            self.assertRaises(TmdbUnreachable),
        ):
            self.at(tmdb, 1, 53)

    def test_an_episode_aired_since_the_season_was_catalogued_is_found(self):
        # A season counts as current while it holds what it last said it had, and
        # only a visit to the series' page moves that figure.
        season = TvSeason.objects.create(
            show=self.show, season_number=1, episode_count=48, translations={}
        )
        for number in range(1, 49):
            TvEpisode.objects.create(
                season=season, episode_number=number, tmdb_episode_id=episode_id(1, number)
            )
        tmdb = FakeTmdb({1: 60})

        self.assertLandsOn(self.at(tmdb, 1, 53), 1, 53)

    def test_a_crossing_onto_a_season_catalogued_short_is_found(self):
        season = TvSeason.objects.create(
            show=self.show, season_number=1, episode_count=48, translations={}
        )
        for number in range(1, 49):
            TvEpisode.objects.create(
                season=season, episode_number=number, tmdb_episode_id=episode_id(1, number)
            )
        tmdb = FakeTmdb({1: 60}, [APOTHECARY_SEASONS])

        self.assertLandsOn(self.at(tmdb, 3, 5), 1, 53)

    def test_an_episode_tmdb_does_not_hold_either_rewrites_nothing(self):
        season = TvSeason.objects.create(
            show=self.show, season_number=1, episode_count=1, translations={}
        )
        TvEpisode.objects.create(season=season, episode_number=1, tmdb_episode_id=episode_id(1, 1))
        tmdb = FakeTmdb({1: 1})

        with patch("tv.numbering.refresh_season_episodes") as refresh:
            self.assertIsNone(self.at(tmdb, 1, 99))
        refresh.assert_not_called()

    def test_a_slot_nothing_has_stays_none(self):
        tmdb = FakeTmdb({1: 60}, [APOTHECARY_SEASONS])

        self.assertIsNone(self.at(tmdb, 3, 13))
        self.assertIsNone(self.at(tmdb, 7, 1))


class StretchAtTests(TestCase):
    """A media server's season, placed from everything it counted."""

    @classmethod
    def setUpTestData(cls):
        cls.show = TvShow.objects.create(tmdb_id=220542, title="The Apothecary Diaries")

    def at(self, tmdb, season, numbers, total=0):
        return stretch_at(
            show=self.show,
            season_number=season,
            episode_numbers=numbers,
            total=total,
            connector=tmdb,
        )

    def assertLandsOn(self, found, season, offset):
        self.assertIsNotNone(found)
        self.assertEqual((found.season.season_number, found.offset), (season, offset))

    def test_a_season_tmdb_has_no_such_number_for_is_a_stretch_of_the_long_one(self):
        tmdb = FakeTmdb({1: 60}, [APOTHECARY_SEASONS, APOTHECARY_COURS])

        self.assertLandsOn(self.at(tmdb, 3, range(1, 13), total=12), 1, 48)

    def test_the_stretch_starts_where_the_season_does_not_where_the_numbers_do(self):
        tmdb = FakeTmdb({1: 60}, [APOTHECARY_SEASONS])

        self.assertLandsOn(self.at(tmdb, 2, [10, 11], total=24), 1, 24)

    def test_a_season_tmdb_holds_at_that_size_costs_no_group(self):
        tmdb = FakeTmdb({1: 60}, [APOTHECARY_SEASONS])

        self.assertLandsOn(self.at(tmdb, 1, range(1, 25), total=24), 1, 0)
        self.assertEqual(tmdb.listings, 0)

    def test_a_season_read_short_of_what_aired_is_read_again(self):
        season = TvSeason.objects.create(
            show=self.show, season_number=1, episode_count=59, translations={}
        )
        for number in range(1, 60):
            TvEpisode.objects.create(
                season=season,
                episode_number=number,
                tmdb_episode_id=episode_id(1, number),
                translations={},
            )
        tmdb = FakeTmdb({1: 60}, [APOTHECARY_SEASONS])

        self.assertLandsOn(self.at(tmdb, 3, [12]), 1, 48)
        self.assertTrue(season.episodes.filter(episode_number=60).exists())

    def test_a_season_that_could_not_be_read_again_is_asked_again(self):
        tmdb = FakeTmdb({1: 60}, [APOTHECARY_SEASONS], down_seasons={1})

        with self.assertRaises(TmdbUnreachable):
            self.at(tmdb, 3, [12])

    def test_a_list_of_groups_left_unread_is_asked_again(self):
        with self.assertRaises(TmdbUnreachable):
            self.at(FakeTmdb({1: 60}, listing_down=True), 3, [12])

    def test_two_groups_that_disagree_place_nothing(self):
        other = a_group("other", "Seasons", a_part("Season 1", 1, 1, 5, 12))
        tmdb = FakeTmdb({1: 60}, [APOTHECARY_SEASONS, other])

        self.assertIsNone(self.at(tmdb, 3, [12]))

    def test_a_number_the_group_stops_short_of_places_nothing(self):
        tmdb = FakeTmdb({1: 60}, [APOTHECARY_SEASONS])

        self.assertIsNone(self.at(tmdb, 3, range(1, 14)))

    def test_a_number_now_on_another_episode_places_nothing(self):
        moved = a_group(
            "seasons", "Seasons", a_part("Season 1", 1, 1, 1, 24), a_part("Season 2", 2, 1, 25, 24)
        )
        moved["parts"][1]["episodes"][4]["id"] = 999
        tmdb = FakeTmdb({1: 60}, [moved])

        self.assertIsNone(self.at(tmdb, 2, [5]))

    def test_a_stretch_on_a_special_places_nothing(self):
        tmdb = FakeTmdb(
            {0: 10, 1: 12},
            [a_group("seasons", "Seasons", a_part("Season 1", 1, 0, 1, 3))],
        )

        self.assertIsNone(self.at(tmdb, 1, [1, 2], total=20))

    def test_numbers_astride_two_tmdb_seasons_place_nothing(self):
        part = a_part("Season 1", 1, 1, 1, 3)
        part["episodes"][2].update(season_number=2, episode_number=1, id=episode_id(2, 1))
        tmdb = FakeTmdb({2: 5}, [a_group("seasons", "Seasons", part)])

        self.assertIsNone(self.at(tmdb, 1, [1, 2, 3]))

    def test_numbers_all_on_one_side_of_where_a_part_crosses_over_still_land(self):
        part = a_part("Season 1", 1, 1, 1, 3)
        part["episodes"][2].update(season_number=2, episode_number=1, id=episode_id(2, 1))
        tmdb = FakeTmdb({1: 2, 2: 5}, [a_group("seasons", "Seasons", part)])

        self.assertLandsOn(self.at(tmdb, 1, [1, 2], total=3), 1, 0)

    def test_a_group_numbering_behind_the_position_places_nothing(self):
        tmdb = FakeTmdb({1: 5}, [a_group("seasons", "Seasons", a_part("Season 1", 1, 1, 0, 3))])

        self.assertIsNone(self.at(tmdb, 1, [1, 2], total=9))

    def test_a_season_too_big_for_tmdbs_of_that_number_goes_where_the_group_says(self):
        black_clover = a_group(
            "seasons", "Seasons", a_part("Season 1", 1, 1, 1, 51), a_part("Season 2", 2, 1, 52, 51)
        )
        tmdb = FakeTmdb({1: 170, 2: 26}, [black_clover])

        self.assertLandsOn(self.at(tmdb, 2, range(1, 4), total=51), 1, 51)

    def test_a_season_too_big_with_no_group_stays_on_tmdbs_of_that_number_uncertainly(self):
        found = self.at(FakeTmdb({1: 12}), 1, range(1, 14), total=13)

        self.assertLandsOn(found, 1, 0)
        self.assertFalse(found.certain)

    def test_a_season_too_big_where_groups_disagree_stays_on_tmdbs_uncertainly(self):
        one = a_group("one", "Seasons", a_part("Season 1", 1, 1, 1, 12))
        other = a_group("other", "Seasons", a_part("Season 1", 1, 1, 5, 12))

        found = self.at(FakeTmdb({1: 12}, [one, other]), 1, range(1, 14), total=13)

        self.assertLandsOn(found, 1, 0)
        self.assertFalse(found.certain)

    def test_a_season_read_short_of_what_tmdb_holds_is_read_again_and_stays_itself(self):
        season = TvSeason.objects.create(
            show=self.show, season_number=1, episode_count=8, translations={}
        )
        for number in range(1, 9):
            TvEpisode.objects.create(
                season=season,
                episode_number=number,
                tmdb_episode_id=episode_id(1, number),
                translations={},
            )

        found = self.at(FakeTmdb({1: 9}), 1, [7, 8, 9], total=9)

        self.assertLandsOn(found, 1, 0)
        self.assertTrue(found.certain)
        self.assertTrue(season.episodes.filter(episode_number=9).exists())

    def test_a_season_bigger_than_the_part_it_crosses_to_is_not_certain(self):
        found = self.at(FakeTmdb({1: 60}, [APOTHECARY_SEASONS]), 3, [1, 2, 3], total=13)

        self.assertLandsOn(found, 1, 48)
        self.assertFalse(found.certain)

    def test_a_library_missing_files_of_a_part_nothing_competes_with_is_certain(self):
        found = self.at(FakeTmdb({1: 60}, [APOTHECARY_SEASONS]), 3, [1, 2, 3], total=9)

        self.assertLandsOn(found, 1, 48)
        self.assertTrue(found.certain)

    def test_a_size_matching_the_part_exactly_settles_it_against_tmdbs_own(self):
        black_clover = a_group(
            "seasons", "Seasons", a_part("Season 1", 1, 1, 1, 51), a_part("Season 2", 2, 1, 52, 51)
        )

        found = self.at(FakeTmdb({1: 170, 2: 26}, [black_clover]), 2, [1, 2, 3], total=51)

        self.assertTrue(found.certain)

    def test_a_season_tmdb_failed_to_serve_is_asked_again_whatever_the_group_says(self):
        tmdb = FakeTmdb({1: 60}, [APOTHECARY_SEASONS], down_seasons={3})

        with self.assertRaises(TmdbUnreachable):
            self.at(tmdb, 3, [1])

    def test_a_season_the_group_puts_elsewhere_and_cannot_finish_is_not_tmdbs_either(self):
        black_clover = a_group(
            "seasons", "Seasons", a_part("Season 1", 1, 1, 1, 51), a_part("Season 2", 2, 1, 52, 51)
        )
        tmdb = FakeTmdb({1: 170, 2: 26}, [black_clover])

        self.assertIsNone(self.at(tmdb, 2, range(1, 53), total=52))

    def test_numbers_tmdbs_season_does_not_hold_at_all_place_nothing(self):
        self.assertIsNone(self.at(FakeTmdb({22: 3}), 22, [4, 5], total=2))

    def test_nothing_is_kept_for_anybody_else_to_read(self):
        self.at(FakeTmdb({1: 60}, [APOTHECARY_SEASONS]), 3, range(1, 13))

        self.assertFalse(TvSourceNumbering.objects.exists())
