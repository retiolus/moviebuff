"""A library whose seasons TMDB files as one long one, from the dump to the account.

The figures are The Apothecary Diaries' and Black Clover's as TMDB publishes them,
because the trap is in the sizes: a season of 24 on a season of 60 is found, and
called watched, by anything that only reads the number on it.
"""

import io
import json

from django.contrib.auth import get_user_model
from django.core.cache import cache
from django.test import TestCase
from django.urls import reverse
from django.utils import timezone

from fedi.models import FediActivity
from imports import services
from imports.matching import Matcher
from imports.models import ImportItem
from moviebuff.visibility import Visibility
from tv.models import TvProgress, TvSeason, TvSourceNumbering, TvWatch
from tv.tests.test_numbering import APOTHECARY_COURS, APOTHECARY_SEASONS, FakeTmdb, a_group, a_part

SERIES_ID = "a" * 32
APOTHECARY = {
    "tmdb_id": 220542,
    "seasons": {1: 60},
    "groups": [APOTHECARY_SEASONS, APOTHECARY_COURS],
}
BLACK_CLOVER = {
    "tmdb_id": 73223,
    "seasons": {1: 170, 2: 26},
    "groups": [
        a_group(
            "seasons",
            "Seasons",
            a_part("Season 1", 1, 1, 1, 51),
            a_part("Season 2", 2, 1, 52, 51),
            a_part("Season 3", 3, 1, 103, 52),
            a_part("Season 4", 4, 1, 155, 16),
            a_part("Season 5", 5, 2, 1, 2),
        )
    ],
}


class ConnectorFor(FakeTmdb):
    """A series as TMDB answers about it, down to the details a catalogue row reads."""

    def __init__(self, series, **fault):
        super().__init__(series["seasons"], series["groups"], **fault)
        self.series = series

    def get_tv_details(self, tv_id, append=None, language=None):
        return {
            "id": tv_id,
            "name": "A series",
            "overview": "",
            "first_air_date": "2023-10-22",
            "seasons": [
                {"season_number": number, "name": f"Season {number}", "episode_count": count}
                for number, count in self.series["seasons"].items()
            ],
            "external_ids": {},
        }


class NumberedStraightThrough(ConnectorFor):
    """One Piece: TMDB's season 22 starts at episode 1089, and no group says so."""

    def get_tv_season_details(self, tv_id, season_number, append=None, language=None):
        data = super().get_tv_season_details(tv_id, season_number, language=language)
        for episode in data["episodes"]:
            episode["episode_number"] += 1088
            episode["id"] += 1088
        return data


def a_dump(series, *seasons):
    """A library saved out of Jellyfin: ``(season, episodes held, how many played)``."""
    items = [
        {
            "Id": SERIES_ID,
            "Type": "Series",
            "Name": "A series",
            "ProductionYear": 2023,
            "ProviderIds": {"Tmdb": str(series["tmdb_id"])},
            "UserData": {"Played": False},
        }
    ]
    for number, held, played in seasons:
        items.append(
            {
                "Id": f"{number:032d}",
                "Type": "Season",
                "IndexNumber": number,
                "SeriesId": SERIES_ID,
                "ChildCount": held,
                "UserData": {},
            }
        )
        items.extend(
            {
                "Id": f"{number:016d}{episode:016d}",
                "Type": "Episode",
                "SeriesId": SERIES_ID,
                "SeriesName": "A series",
                "ParentIndexNumber": number,
                "IndexNumber": episode,
                "UserData": {"Played": episode <= played, "LastPlayedDate": "2025-01-02T20:00:00Z"},
            }
            for episode in range(1, held + 1)
        )
    return io.BytesIO(json.dumps({"Items": items}).encode())


class RenumberedSeasonTests(TestCase):
    def setUp(self):
        cache.clear()
        self.user = get_user_model().objects.create_user("member", password="x")

    def scanned(self, series, *seasons, **fault):
        job = services.start(self.user, "jellyfin", a_dump(series, *seasons))
        services.scan(job, matcher=Matcher(connector=ConnectorFor(series, **fault)))
        return job

    def imported(self, series, *seasons):
        job = self.scanned(series, *seasons)
        services.apply(job)
        return job

    def ticks(self):
        return sorted(
            TvWatch.objects.filter(user=self.user, episode__isnull=False).values_list(
                "episode__season__season_number", "episode__episode_number"
            )
        )

    def standing(self, **subject):
        return TvProgress.objects.get(user=self.user, **subject).state

    def test_a_season_tmdb_has_no_such_number_for_lands_on_its_stretch_of_the_long_one(self):
        item = self.scanned(APOTHECARY, (3, 12, 12)).items.get()

        self.assertEqual(item.season.season_number, 1)
        self.assertEqual(item.episode_offset, 48)
        self.assertEqual(item.state, ImportItem.MATCHED)
        self.assertTrue(item.selected)
        self.assertEqual(item.note, "")

    def test_it_ticks_the_episodes_it_means_and_no_others(self):
        self.imported(APOTHECARY, (3, 12, 12))

        self.assertEqual(self.ticks(), [(1, number) for number in range(49, 61)])

    def test_the_episodes_a_library_kept_are_crossed_one_by_one(self):
        # Season 2 kept on disk only from its tenth episode: the counting reading,
        # from the start of the stretch, would tick nine it does not have.
        dump = json.load(a_dump(APOTHECARY, (2, 15, 0)))
        for item in dump["Items"]:
            if item["Type"] == "Episode":
                item["IndexNumber"] += 9
                item["UserData"]["Played"] = True
        job = services.start(self.user, "jellyfin", io.BytesIO(json.dumps(dump).encode()))
        services.scan(job, matcher=Matcher(connector=ConnectorFor(APOTHECARY)))
        services.apply(job)

        self.assertEqual(self.ticks(), [(1, number) for number in range(34, 49)])

    def test_a_first_season_shorter_than_tmdbs_leaves_the_rest_of_it_alone(self):
        job = self.imported(APOTHECARY, (1, 24, 24))

        self.assertEqual(self.ticks(), [(1, number) for number in range(1, 25)])
        self.assertEqual(job.items.get().state, ImportItem.APPLIED)
        season = TvSeason.objects.get(season_number=1)
        self.assertEqual(self.standing(season=season), TvProgress.WATCHING)
        self.assertEqual(self.standing(show=season.show), TvProgress.WATCHING)

    def test_a_stretch_is_not_announced_as_the_whole_of_the_season(self):
        # "Watched The Apothecary Diaries — Season 1", served to anybody reading the
        # outbox, about 24 episodes of 60.
        self.imported(APOTHECARY, (1, 24, 24))

        self.assertFalse(TvWatch.objects.filter(user=self.user, episode__isnull=True).exists())
        self.assertFalse(FediActivity.objects.exists())

    def test_every_stretch_together_finish_the_season(self):
        self.imported(APOTHECARY, (1, 24, 24), (2, 24, 24), (3, 12, 12))

        self.assertEqual(self.ticks(), [(1, number) for number in range(1, 61)])
        season = TvSeason.objects.get(season_number=1)
        self.assertEqual(self.standing(season=season), TvProgress.WATCHED)
        self.assertEqual(self.standing(show=season.show), TvProgress.WATCHED)
        viewing = TvWatch.objects.get(user=self.user, season=season)
        # The history draws one line for it, whichever row happened to be the last.
        self.assertEqual(TvWatch.objects.filter(user=self.user, swept_by=viewing).count(), 60)
        self.assertEqual(FediActivity.objects.count(), 1)

    def test_the_stretches_finish_it_in_whatever_order_they_arrive(self):
        self.imported(APOTHECARY, (3, 12, 12), (1, 24, 24), (2, 24, 24))

        self.assertEqual(len(self.ticks()), 60)
        self.assertEqual(
            self.standing(season=TvSeason.objects.get(season_number=1)), TvProgress.WATCHED
        )
        self.assertEqual(FediActivity.objects.count(), 1)

    def test_the_viewing_is_dated_by_the_last_episode_not_by_the_last_row(self):
        dump = json.load(a_dump(APOTHECARY, (1, 24, 24), (2, 24, 24), (3, 12, 12)))
        for item in dump["Items"]:
            if item["Type"] == "Episode" and item["ParentIndexNumber"] == 1:
                item["UserData"]["LastPlayedDate"] = "2025-06-01T20:00:00Z"
            elif item["Type"] == "Episode":
                item["UserData"]["LastPlayedDate"] = "2024-06-01T20:00:00Z"
        job = services.start(self.user, "jellyfin", io.BytesIO(json.dumps(dump).encode()))
        services.scan(job, matcher=Matcher(connector=ConnectorFor(APOTHECARY)))
        services.apply(job)

        season = TvSeason.objects.get(season_number=1)
        viewing = TvWatch.objects.get(user=self.user, season=season)
        self.assertEqual(viewing.watched_date.year, 2025)
        third_stretch = TvWatch.objects.get(user=self.user, episode__episode_number=60)
        self.assertEqual(third_stretch.watched_date.year, 2024)

    def test_a_season_finished_by_hand_before_the_import_is_finished_by_it(self):
        show_row = self.scanned(APOTHECARY, (1, 24, 24)).items.get().show
        season = show_row.seasons.get(season_number=1)
        for episode in season.episodes.filter(episode_number__lte=48):
            TvWatch.objects.create(user=self.user, episode=episode, watched_date=timezone.now())

        self.imported(APOTHECARY, (3, 12, 12))

        self.assertTrue(TvWatch.objects.filter(user=self.user, season=season).exists())
        self.assertEqual(self.standing(season=season), TvProgress.WATCHED)

    def test_importing_the_same_library_twice_changes_nothing(self):
        self.imported(APOTHECARY, (1, 24, 24), (2, 24, 24), (3, 12, 12))
        before = self.ticks()

        self.imported(APOTHECARY, (1, 24, 24), (2, 24, 24), (3, 12, 12))

        self.assertEqual(self.ticks(), before)
        self.assertEqual(FediActivity.objects.count(), 1)

    def test_a_stretch_already_ticked_says_it_added_nothing(self):
        self.imported(APOTHECARY, (1, 24, 24))

        again = self.imported(APOTHECARY, (1, 24, 24))

        self.assertEqual(again.items.get().state, ImportItem.UNCHANGED)

    def test_a_stretch_under_a_private_viewing_stays_as_private_as_it(self):
        season = self.scanned(APOTHECARY, (1, 24, 24)).items.get().season
        TvWatch.objects.create(
            user=self.user, season=season, watched_date=timezone.now(), visibility=Visibility.DIRECT
        )

        self.imported(APOTHECARY, (3, 12, 12))

        ticks = TvWatch.objects.filter(user=self.user, episode__isnull=False)
        self.assertEqual(set(ticks.values_list("visibility", flat=True)), {Visibility.DIRECT})

    def test_a_library_numbered_tmdbs_way_is_taken_at_its_word(self):
        # All 170 under season 1, as TMDB has them: not a stretch of anything,
        # although the group has a season 1 of 51.
        connector = ConnectorFor(BLACK_CLOVER)
        job = services.start(self.user, "jellyfin", a_dump(BLACK_CLOVER, (1, 170, 170), (2, 26, 3)))
        services.scan(job, matcher=Matcher(connector=connector))

        items = {item.season_number: item for item in job.items.all()}
        self.assertEqual(items[1].season.season_number, 1)
        self.assertEqual(items[1].episode_offset, 0)
        self.assertEqual(items[2].season.season_number, 2)
        self.assertEqual(items[2].episode_offset, 0)
        # Nobody needed the crossing, so nobody paid for it.
        self.assertEqual(connector.group_reads, [])

    def test_a_season_bigger_than_tmdbs_of_that_number_is_not_tmdbs(self):
        # TMDB has a season 2 of 26. A library's season 2 of 51 is not it, even for
        # the three episodes played, which that season also numbers.
        item = self.scanned(BLACK_CLOVER, (2, 51, 3)).items.get()

        self.assertEqual(item.season.season_number, 1)
        self.assertEqual(item.episode_offset, 51)

    def test_a_size_neither_reading_has_is_offered_rather_than_ticked(self):
        # 27 files against TMDB's season 2 of 26 and the group's season 2 of 51.
        item = self.scanned(BLACK_CLOVER, (2, 27, 3)).items.get()

        self.assertEqual(item.state, ImportItem.DOUBTFUL)
        self.assertFalse(item.selected)

    def test_a_season_tmdb_failed_to_serve_is_not_read_as_one_it_lacks(self):
        # TMDB's own season 2 of 26 is the right reading, and the group would otherwise
        # send it to season 1 for as long as the outage lasted.
        item = self.scanned(BLACK_CLOVER, (2, 26, 3), down_seasons={2}).items.get()

        self.assertIsNone(item.season)
        self.assertEqual(item.state, ImportItem.DOUBTFUL)
        self.assertFalse(item.selected)

    def test_a_season_the_group_puts_on_another_tmdb_season_goes_there(self):
        item = self.scanned(BLACK_CLOVER, (5, 2, 2)).items.get()

        self.assertEqual(item.season.season_number, 2)
        self.assertEqual(item.episode_offset, 0)

    def test_a_season_no_group_crosses_stays_on_the_series_and_unticked(self):
        item = self.scanned({**APOTHECARY, "groups": []}, (3, 12, 12)).items.get()

        self.assertIsNone(item.season)
        self.assertEqual(item.state, ImportItem.DOUBTFUL)
        self.assertFalse(item.selected)
        self.assertIn("season", item.note)

    def test_a_season_numbered_past_tmdbs_is_not_declared_watched_over_nothing(self):
        # Episode 1 of it is no row here, and set_watched reads no episodes at all as
        # taking the member's word for the whole season.
        series = {"tmdb_id": 37854, "seasons": {22: 31}, "groups": []}
        job = services.start(self.user, "jellyfin", a_dump(series, (22, 3, 3)))
        services.scan(job, matcher=Matcher(connector=NumberedStraightThrough(series)))

        item = job.items.get()
        self.assertIsNone(item.season)
        self.assertEqual(item.state, ImportItem.DOUBTFUL)
        self.assertFalse(item.selected)

    def test_tmdb_being_out_leaves_the_row_for_a_person_rather_than_failing_it(self):
        item = self.scanned(APOTHECARY, (3, 12, 12), listing_down=True).items.get()

        self.assertIsNotNone(item.show)
        self.assertIsNone(item.season)
        self.assertEqual(item.state, ImportItem.DOUBTFUL)
        self.assertFalse(item.selected)

    def test_what_one_library_settled_is_not_left_for_everybody_elses_events(self):
        # Filed as a row, this member's season 2 of 51 would be what any other
        # member's S02E05 read first, on a server where theirs means TMDB's own.
        self.imported(BLACK_CLOVER, (2, 51, 51))

        self.assertFalse(TvSourceNumbering.objects.exists())

    def test_the_review_page_tells_stretches_of_one_season_apart(self):
        job = self.scanned(APOTHECARY, (1, 24, 24), (2, 24, 24), (3, 12, 12))
        self.client.force_login(self.user)

        page = self.client.get(reverse("import_review", args=[job.pk]))

        self.assertContains(page, "S01E25–E48")
        self.assertContains(page, "S01E49–E60")
        self.assertNotContains(page, "S01E01–E24")


class SeasonStoppedPartWayTests(TestCase):
    """A season not played through carries no shelf, and how far it got is still real."""

    def setUp(self):
        cache.clear()
        self.user = get_user_model().objects.create_user("member", password="x")
        self.ordinary = {"tmdb_id": 1396, "seasons": {1: 7, 2: 13}, "groups": []}

    def imported(self, series, *seasons):
        job = services.start(self.user, "jellyfin", a_dump(series, *seasons))
        services.scan(job, matcher=Matcher(connector=ConnectorFor(series)))
        services.apply(job)
        return job

    def ticks(self):
        return sorted(
            TvWatch.objects.filter(user=self.user, episode__isnull=False).values_list(
                "episode__season__season_number", "episode__episode_number"
            )
        )

    def test_it_ticks_what_was_played_and_says_so(self):
        item = self.imported(self.ordinary, (2, 13, 3)).items.get()

        self.assertEqual(self.ticks(), [(2, 1), (2, 2), (2, 3)])
        self.assertEqual(item.state, ImportItem.APPLIED)
        self.assertEqual(item.outcome, "Ticked off 3 episodes.")

    def test_it_counts_as_under_way_and_announces_nothing(self):
        self.imported(self.ordinary, (2, 13, 3))

        season = TvSeason.objects.get(season_number=2)
        standing = TvProgress.objects.get(user=self.user, season=season)
        self.assertEqual(standing.state, TvProgress.WATCHING)
        self.assertTrue(standing.derived)
        self.assertFalse(TvWatch.objects.filter(user=self.user, season=season).exists())
        self.assertFalse(FediActivity.objects.exists())

    def test_it_lands_on_its_stretch_of_a_long_season(self):
        self.imported(APOTHECARY, (2, 24, 5))

        self.assertEqual(self.ticks(), [(1, number) for number in range(25, 30)])

    def test_importing_it_twice_adds_nothing_the_second_time(self):
        self.imported(self.ordinary, (2, 13, 3))

        item = self.imported(self.ordinary, (2, 13, 3)).items.get()

        self.assertEqual(item.state, ImportItem.UNCHANGED)
        self.assertEqual(len(self.ticks()), 3)

    def test_a_standing_they_typed_stays(self):
        show = ConnectorFor(self.ordinary)
        job = services.start(self.user, "jellyfin", a_dump(self.ordinary, (2, 13, 3)))
        services.scan(job, matcher=Matcher(connector=show))
        season = job.items.get().season
        typed = TvProgress.objects.create(user=self.user, season=season, state=TvProgress.DROPPED)

        services.apply(job)

        typed.refresh_from_db()
        self.assertEqual(typed.state, TvProgress.DROPPED)
        self.assertFalse(typed.derived)
        self.assertEqual(len(self.ticks()), 3)

    def test_the_row_that_finishes_a_season_counts_as_finishing_it(self):
        # Season 3's thirteenth file is unplayed, and TMDB only ever had twelve.
        job = services.start(
            self.user, "jellyfin", a_dump(APOTHECARY, (1, 24, 24), (2, 24, 24), (3, 13, 12))
        )
        services.scan(job, matcher=Matcher(connector=ConnectorFor(APOTHECARY)))
        doubtful = job.items.filter(season_number=3)
        self.assertEqual(doubtful.get().state, ImportItem.DOUBTFUL)
        doubtful.update(selected=True)

        services.apply(job)

        season = TvSeason.objects.get(season_number=1)
        self.assertEqual(len(self.ticks()), 60)
        self.assertTrue(TvWatch.objects.filter(user=self.user, season=season).exists())
        self.assertEqual(
            TvProgress.objects.get(user=self.user, season=season).state, TvProgress.WATCHED
        )

    def test_one_left_on_the_series_writes_nothing_even_if_ticked_by_hand(self):
        # Nothing placed it, so "three episodes" would be the series' first three.
        series = {**APOTHECARY, "groups": []}
        job = services.start(self.user, "jellyfin", a_dump(series, (3, 12, 3)))
        services.scan(job, matcher=Matcher(connector=ConnectorFor(series)))
        rows = job.items.filter(season__isnull=True)
        self.assertEqual(rows.get().state, ImportItem.DOUBTFUL)
        rows.update(selected=True)

        services.apply(job)

        self.assertEqual(self.ticks(), [])
        self.assertFalse(TvProgress.objects.filter(user=self.user).exists())

    def test_nothing_is_declared_when_no_episode_it_names_is_here(self):
        series = {"tmdb_id": 1396, "seasons": {1: 7}, "groups": []}
        job = services.start(self.user, "jellyfin", a_dump(series, (1, 7, 3)))
        services.scan(job, matcher=Matcher(connector=ConnectorFor(series)))
        job.items.update(episode_numbers=[90, 91, 92])

        services.apply(job)

        self.assertEqual(self.ticks(), [])
        self.assertFalse(TvProgress.objects.filter(user=self.user).exists())

    def test_a_count_with_no_rows_to_land_on_is_not_taken_for_watched(self):
        job = services.start(self.user, "jellyfin", a_dump(self.ordinary, (2, 13, 3)))
        services.scan(job, matcher=Matcher(connector=ConnectorFor(self.ordinary)))
        job.items.update(episode_numbers=[])
        job.items.get().season.episodes.all().delete()

        services.apply(job)

        self.assertFalse(TvProgress.objects.filter(user=self.user).exists())
        self.assertFalse(TvWatch.objects.filter(user=self.user).exists())


class SeriesNumberedAlikeTests(TestCase):
    """What the crossing must leave as it was on a series numbered alike on both sides."""

    def setUp(self):
        cache.clear()
        self.user = get_user_model().objects.create_user("member", password="x")

    def test_an_ordinary_season_watched_through_is_still_one_viewing(self):
        series = {"tmdb_id": 1396, "seasons": {1: 7, 2: 13}, "groups": []}
        connector = ConnectorFor(series)
        job = services.start(self.user, "jellyfin", a_dump(series, (2, 13, 13)))
        services.scan(job, matcher=Matcher(connector=connector))
        services.apply(job)

        season = TvSeason.objects.get(season_number=2)
        self.assertTrue(TvWatch.objects.filter(user=self.user, season=season).exists())
        self.assertEqual(
            TvProgress.objects.get(user=self.user, season=season).state, TvProgress.WATCHED
        )
        self.assertEqual(connector.group_reads, [])
        self.assertEqual(connector.listings, 0)

    def test_a_file_too_many_keeps_the_season_it_is_on_for_a_person_to_check(self):
        # Thirteen on disk against TMDB's twelve, and nobody has published a crossing.
        # A file too many, or Black Clover's 51 against 26: only a person can say.
        series = {"tmdb_id": 1396, "seasons": {1: 12}, "groups": []}
        job = services.start(self.user, "jellyfin", a_dump(series, (1, 13, 13)))
        services.scan(job, matcher=Matcher(connector=ConnectorFor(series)))

        item = job.items.get()
        self.assertEqual(item.season.season_number, 1)
        self.assertEqual(item.state, ImportItem.DOUBTFUL)
        self.assertFalse(item.selected)
        self.assertIn("TMDB", item.note)
