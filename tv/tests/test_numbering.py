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
from tv.numbering import episode_at
from tv.services import TmdbUnreachable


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
    def setUp(self):
        self.show = TvShow.objects.create(tmdb_id=220542, title="The Apothecary Diaries")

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
