"""Reading a Jellyfin library dump into entries: episodes fold into seasons, and counting must not
misread a half-watched season.
"""

import io
import json

from django.test import SimpleTestCase, override_settings
from django.utils import timezone

from connectors.plugin_payload import read
from imports.sources import MOVIE, SOURCE_CHOICES, TV, WATCHED, WATCHLIST, source


def user_data(**changes) -> dict:
    state = {"Played": False, "IsFavorite": False, "Rating": None, "PlayCount": 0}
    state.update(changes)
    return state


def movie_row(item_id, name, *, year=1999, ids=None, **changes) -> dict:
    return {
        "Id": item_id,
        "Name": name,
        "Type": "Movie",
        "ProductionYear": year,
        "ProviderIds": {"Tmdb": "603"} if ids is None else ids,
        "UserData": user_data(**changes),
    }


def series_row(item_id, name, *, year=2008, ids=None, **changes) -> dict:
    return {
        "Id": item_id,
        "Name": name,
        "Type": "Series",
        "ProductionYear": year,
        "ProviderIds": {"Tmdb": "1396"} if ids is None else ids,
        "UserData": user_data(**changes),
    }


def episode_row(
    item_id, series_id, name, *, series_name="Breaking Bad", season=1, number=1, **changes
) -> dict:
    return {
        "Id": item_id,
        "Name": name,
        "Type": "Episode",
        "SeriesId": series_id,
        "SeriesName": series_name,
        "ParentIndexNumber": season,
        "IndexNumber": number,
        "UserData": user_data(**changes),
    }


def season_row(series_id, *, number=1, episodes=None, **changes) -> dict:
    row = {
        "Id": f"season{series_id[:8]}{number}",
        "Name": f"Season {number}",
        "Type": "Season",
        "SeriesId": series_id,
        "SeriesName": "Breaking Bad",
        "IndexNumber": number,
        "UserData": user_data(**changes),
    }
    if episodes is not None:
        row["ChildCount"] = episodes
    return row


def dump(*items) -> io.BytesIO:
    body = {"Items": list(items), "TotalRecordCount": len(items), "StartIndex": 0}
    return io.BytesIO(json.dumps(body).encode())


def entries(*items) -> list:
    return source("jellyfin").entries(dump(*items))


def by_title(found) -> dict:
    return {entry.title: entry for entry in found}


class RegistryTests(SimpleTestCase):
    def test_the_source_is_both_offered_and_readable(self):
        self.assertIsNotNone(source("jellyfin"))
        self.assertIn("jellyfin", [key for key, _label in SOURCE_CHOICES])


class MovieTests(SimpleTestCase):
    def test_a_played_film_arrives_watched_and_carries_its_number(self):
        found = entries(
            movie_row("9a8b7c6d5e4f30211223344556677889", "The Matrix", Played=True, PlayCount=1)
        )

        self.assertEqual(len(found), 1)
        entry = found[0]
        self.assertEqual(entry.kind, MOVIE)
        self.assertTrue(entry.is_movie)
        self.assertEqual(entry.title, "The Matrix")
        self.assertEqual(entry.year, 1999)
        self.assertEqual(entry.shelf, WATCHED)
        self.assertEqual(entry.ids, {"tmdb": "603"})

    def test_a_starred_film_nobody_has_played_is_one_to_watch(self):
        found = entries(movie_row("1" * 32, "Heat", IsFavorite=True))

        self.assertEqual(found[0].shelf, WATCHLIST)

    def test_a_film_played_and_starred_stays_watched(self):
        found = entries(movie_row("2" * 32, "Heat", Played=True, IsFavorite=True))

        self.assertEqual(found[0].shelf, WATCHED)

    def test_a_film_the_member_never_touched_is_left_out(self):
        self.assertEqual(entries(movie_row("3" * 32, "Heat")), [])

    def test_a_grade_out_of_ten_arrives_out_of_five_and_a_like_is_no_grade(self):
        found = entries(
            movie_row("4" * 32, "Heat", Played=True, Rating=9.0),
            movie_row("5" * 32, "Casino", Played=True, Rating=0.0),
            # Jellyfin keeps a like as 10 and a dislike as 1.
            movie_row("7" * 32, "Ronin", Played=True, Rating=10.0),
            movie_row("8" * 32, "Thief", Played=True, Rating=1.0),
        )

        self.assertEqual([entry.rating for entry in found], [4.5, None, None, None])

    def test_a_grade_alone_is_worth_an_entry_without_a_shelf(self):
        found = entries(movie_row("6" * 32, "Heat", Rating=7.0))

        self.assertEqual(found[0].rating, 3.5)
        self.assertEqual(found[0].shelf, "")

    @override_settings(TIME_ZONE="Europe/Paris")
    def test_the_day_it_was_last_played_is_the_day_it_was_watched(self):
        found = entries(
            movie_row("7" * 32, "Heat", Played=True, LastPlayedDate="2026-08-21T20:14:07.1234567Z")
        )

        self.assertEqual(found[0].watched_date.isoformat(), "2026-08-21")

    @override_settings(TIME_ZONE="Europe/Paris")
    def test_a_film_finished_after_midnight_is_dated_the_day_the_member_saw_it(self):
        # 22:14 UTC is a quarter past midnight in Paris: the member's day, not the stamp's.
        found = entries(
            movie_row("7" * 32, "Heat", Played=True, LastPlayedDate="2026-08-21T22:14:07.1234567Z")
        )

        self.assertEqual(found[0].watched_date.isoformat(), "2026-08-22")

    @override_settings(TIME_ZONE="Europe/Paris")
    def test_a_dump_dates_a_play_the_day_the_live_connection_does(self):
        """One play arriving by the live hook and by a later dump must be filed under one day."""
        stamp = "2026-08-21T22:14:07.1234567Z"
        row = movie_row("7" * 32, "Heat", Played=True, LastPlayedDate=stamp)
        live = read(
            json.dumps(
                {
                    "version": 1,
                    "event": "marked_watched",
                    "item": {"type": "Movie", "name": "Heat", "provider_ids": {"Tmdb": "949"}},
                    "state": {"played": True, "played_at": stamp},
                }
            )
        )

        self.assertEqual(entries(row)[0].watched_date.isoformat(), "2026-08-22")
        self.assertEqual(timezone.localdate(live.played_at).isoformat(), "2026-08-22")

    @override_settings(TIME_ZONE="America/Denver")
    def test_a_day_stated_without_an_hour_is_taken_at_its_word(self):
        # A cell with no hour states no timezone: reading it as UTC midnight would move it a day
        # west.
        found = entries(movie_row("8" * 32, "Heat", Played=True, LastPlayedDate="2026-08-21"))

        self.assertEqual(found[0].watched_date.isoformat(), "2026-08-21")


class SeasonTests(SimpleTestCase):
    def test_a_run_of_episodes_folds_into_one_entry_per_season(self):
        series = series_row("0" * 32, "Breaking Bad")
        found = entries(
            series,
            episode_row("a" * 32, "0" * 32, "Ozymandias", season=5, number=14, Played=True),
            episode_row("b" * 32, "0" * 32, "Granite State", season=5, number=15, Played=True),
            episode_row("c" * 32, "0" * 32, "Felina", season=5, number=16),
            episode_row("d" * 32, "0" * 32, "Pilot", season=1, number=1, Played=True),
        )

        self.assertEqual(len(found), 2)
        seasons = {entry.source_ref: entry for entry in found}
        fifth = seasons[f"{'0' * 32}:s5"]
        self.assertEqual(fifth.kind, TV)
        self.assertEqual((fifth.episodes_watched, fifth.episodes_total), (2, 3))
        first = seasons[f"{'0' * 32}:s1"]
        self.assertEqual((first.episodes_watched, first.episodes_total), (1, 1))

    def test_a_season_says_which_season_of_the_series_it_is(self):
        # The count is season-local and the row's numbers name the series, so this figure says
        # which part.
        found = entries(
            series_row("0" * 32, "Breaking Bad"),
            episode_row("a" * 32, "0" * 32, "Ozymandias", season=5, number=14, Played=True),
        )

        self.assertEqual(found[0].season_number, 5)
        self.assertEqual(found[0].ids, {"tmdb": "1396"})

    def test_a_season_says_which_of_its_episodes_were_played(self):
        # A count alone reads as the first so many: three watched last episodes would tick the
        # first three.
        found = entries(
            series_row("0" * 32, "Breaking Bad"),
            episode_row("a" * 32, "0" * 32, "Ozymandias", season=5, number=14, Played=True),
            episode_row("b" * 32, "0" * 32, "Granite State", season=5, number=15, Played=True),
            episode_row("c" * 32, "0" * 32, "Felina", season=5, number=16),
        )

        self.assertEqual(found[0].episode_numbers, (14, 15))

    def test_a_season_whose_episodes_are_unnumbered_falls_back_to_the_count(self):
        found = entries(
            series_row("0" * 32, "Breaking Bad"),
            episode_row("a" * 32, "0" * 32, "Ozymandias", season=5, number=14, Played=True),
            episode_row("b" * 32, "0" * 32, "?", season=5, number=None, Played=True),
        )

        self.assertEqual(found[0].episode_numbers, ())
        self.assertEqual(found[0].episodes_watched, 2)

    def test_an_episode_that_cannot_say_which_season_it_is_says_nothing_at_all(self):
        # A file Jellyfin could not place has no season: it would land on the series and declare
        # it all watched.
        found = entries(
            episode_row("a" * 32, "0" * 32, "Somewhere", season=None, number=None, Played=True),
        )

        self.assertEqual(found, [])

    def test_a_season_is_watched_only_once_every_episode_of_it_has_been(self):
        found = entries(
            series_row("0" * 32, "Breaking Bad"),
            episode_row("a" * 32, "0" * 32, "Ozymandias", season=5, number=14, Played=True),
            episode_row("b" * 32, "0" * 32, "Granite State", season=5, number=15),
        )

        self.assertEqual(found[0].shelf, "")
        self.assertEqual((found[0].episodes_watched, found[0].episodes_total), (1, 2))

    def test_a_season_watched_through_says_so(self):
        found = entries(
            series_row("0" * 32, "Breaking Bad"),
            episode_row("a" * 32, "0" * 32, "Ozymandias", season=5, number=14, Played=True),
            episode_row("b" * 32, "0" * 32, "Felina", season=5, number=16, Played=True),
        )

        self.assertEqual(found[0].shelf, WATCHED)

    def test_a_starred_episode_is_not_a_season_somebody_means_to_watch(self):
        # Starring one episode once put a never-started season on the watchlist.
        found = entries(
            series_row("0" * 32, "Breaking Bad"),
            episode_row("a" * 32, "0" * 32, "Ozymandias", season=5, number=14, IsFavorite=True),
            episode_row("b" * 32, "0" * 32, "Granite State", season=5, number=15),
        )

        self.assertEqual(found, [])

    def test_a_star_on_an_episode_of_a_season_in_progress_changes_nothing_either(self):
        found = entries(
            series_row("0" * 32, "Breaking Bad"),
            episode_row("a" * 32, "0" * 32, "Ozymandias", season=5, number=14, Played=True),
            episode_row("b" * 32, "0" * 32, "Granite State", season=5, number=15, IsFavorite=True),
        )

        self.assertEqual(found[0].shelf, "")
        self.assertEqual((found[0].episodes_watched, found[0].episodes_total), (1, 2))

    def test_a_show_is_still_something_a_star_says_you_mean_to_watch(self):
        found = entries(series_row("0" * 32, "Breaking Bad", IsFavorite=True))

        self.assertEqual(found[0].shelf, WATCHLIST)

    def test_the_season_says_how_many_episodes_it_holds_and_the_count_is_read_off_it(self):
        # A fetch carries the episodes *played*: counting its rows would make every season look
        # finished.
        found = entries(
            series_row("0" * 32, "Breaking Bad"),
            season_row("0" * 32, number=5, episodes=16),
            episode_row("a" * 32, "0" * 32, "Ozymandias", season=5, number=14, Played=True),
        )

        self.assertEqual((found[0].episodes_watched, found[0].episodes_total), (1, 16))
        self.assertEqual(found[0].shelf, "")

    def test_a_season_whose_own_row_agrees_it_is_finished_says_so(self):
        found = entries(
            series_row("0" * 32, "Breaking Bad"),
            season_row("0" * 32, number=5, episodes=2),
            episode_row("a" * 32, "0" * 32, "Ozymandias", season=5, number=14, Played=True),
            episode_row("b" * 32, "0" * 32, "Felina", season=5, number=16, Played=True),
        )

        self.assertEqual(found[0].shelf, WATCHED)
        self.assertEqual(found[0].episode_numbers, (14, 16))

    def test_a_season_stating_fewer_episodes_than_were_played_is_not_believed(self):
        found = entries(
            series_row("0" * 32, "Breaking Bad"),
            season_row("0" * 32, number=5, episodes=1),
            episode_row("a" * 32, "0" * 32, "Ozymandias", season=5, number=14, Played=True),
            episode_row("b" * 32, "0" * 32, "Felina", season=5, number=16, Played=True),
        )

        self.assertEqual((found[0].episodes_watched, found[0].episodes_total), (2, 2))

    def test_a_dump_with_no_season_rows_still_counts_its_episodes(self):
        # The file road carries every episode and no season rows.
        found = entries(
            series_row("0" * 32, "Breaking Bad"),
            episode_row("a" * 32, "0" * 32, "Ozymandias", season=5, number=14, Played=True),
            episode_row("b" * 32, "0" * 32, "Granite State", season=5, number=15),
        )

        self.assertEqual((found[0].episodes_watched, found[0].episodes_total), (1, 2))

    def test_a_season_row_is_never_an_entry_of_its_own(self):
        found = entries(
            series_row("0" * 32, "Breaking Bad"),
            season_row("0" * 32, number=5, episodes=16, IsFavorite=True, Played=True),
        )

        self.assertEqual(found, [])

    def test_a_season_nobody_has_started_is_left_out(self):
        found = entries(
            series_row("0" * 32, "Breaking Bad"),
            episode_row("a" * 32, "0" * 32, "Ozymandias", season=5, number=14),
        )

        self.assertEqual(found, [])

    def test_a_season_is_named_and_numbered_by_the_show_it_belongs_to(self):
        # The catalogue numbers live on the show's own row; a dump of episodes has only the
        # repeated name.
        found = entries(
            series_row("0" * 32, "Breaking Bad", ids={"Tmdb": "1396", "TVDB": "81189"}),
            episode_row("a" * 32, "0" * 32, "Ozymandias", season=5, number=14, Played=True),
        )

        self.assertEqual(found[0].title, "Breaking Bad")
        self.assertEqual(found[0].year, 2008)
        self.assertEqual(found[0].ids, {"tmdb": "1396", "tvdb": "81189"})

    @override_settings(TIME_ZONE="Europe/Paris")
    def test_the_season_is_dated_by_its_last_episode_and_each_episode_by_its_own(self):
        found = entries(
            series_row("0" * 32, "Breaking Bad"),
            episode_row(
                "a" * 32,
                "0" * 32,
                "Ozymandias",
                season=5,
                number=14,
                Played=True,
                LastPlayedDate="2026-03-04T21:00:00.0000000Z",
            ),
            episode_row(
                "b" * 32,
                "0" * 32,
                "Felina",
                season=5,
                number=16,
                Played=True,
                LastPlayedDate="2026-03-01T21:00:00.0000000Z",
            ),
        )

        self.assertEqual(found[0].watched_date.isoformat(), "2026-03-04")
        days = {number: day.isoformat() for number, day in found[0].episode_days}
        self.assertEqual(days, {14: "2026-03-04", 16: "2026-03-01"})

    @override_settings(TIME_ZONE="Europe/Paris")
    def test_a_season_finished_after_midnight_is_dated_the_day_the_member_saw_it(self):
        found = entries(
            series_row("0" * 32, "Breaking Bad"),
            episode_row(
                "a" * 32,
                "0" * 32,
                "Felina",
                season=5,
                number=16,
                Played=True,
                LastPlayedDate="2026-03-04T23:00:00.0000000Z",
            ),
        )

        self.assertEqual(found[0].watched_date.isoformat(), "2026-03-05")

    def test_two_shows_do_not_fold_into_one_another(self):
        found = entries(
            series_row("0" * 32, "Breaking Bad"),
            series_row("f" * 32, "The Wire", ids={"Tmdb": "1438"}),
            episode_row("a" * 32, "0" * 32, "Pilot", season=1, number=1, Played=True),
            episode_row(
                "b" * 32,
                "f" * 32,
                "The Target",
                series_name="The Wire",
                season=1,
                number=1,
                Played=True,
            ),
        )

        self.assertEqual(len({entry.source_ref for entry in found}), 2)
        self.assertEqual(sorted(by_title(found)), ["Breaking Bad", "The Wire"])


class ShapeTests(SimpleTestCase):
    def test_the_same_library_read_twice_names_its_rows_the_same_way(self):
        # A re-import finds what it wrote by these references: a season has no identifier of its
        # own.
        rows = (
            movie_row("9a8b7c6d5e4f30211223344556677889", "The Matrix", Played=True),
            series_row("0" * 32, "Breaking Bad"),
            episode_row("a" * 32, "0" * 32, "Ozymandias", season=5, number=14, Played=True),
        )

        first = source("jellyfin").entries(dump(*rows))
        second = source("jellyfin").entries(dump(*rows))

        self.assertEqual(
            [entry.source_ref for entry in first], [entry.source_ref for entry in second]
        )
        self.assertEqual(len({entry.source_ref for entry in first}), 2)

    def test_a_bare_list_is_read_as_readily_as_the_answer_around_it(self):
        rows = [movie_row("9a8b7c6d5e4f30211223344556677889", "The Matrix", Played=True)]
        bare = io.BytesIO(json.dumps(rows).encode())

        self.assertEqual(len(source("jellyfin").entries(bare)), 1)

    @override_settings(TIME_ZONE="Europe/Paris")
    def test_values_of_the_wrong_kind_are_skipped_rather_than_crashed_on(self):
        film = movie_row("9a8b7c6d5e4f30211223344556677889", "The Matrix", Played=True)
        episode = episode_row("a" * 32, "0" * 32, "Pilot", Played=True)
        cases = {
            "name that is a number": [{**film, "Name": 5}],
            "series name that is a number": [{**episode, "SeriesId": None, "SeriesName": 5}],
            "series id that is a number": [{**episode, "SeriesId": 7}],
            "user data that is a list": [{**film, "UserData": [1]}, {**episode, "UserData": [1]}],
            "user data that is text": [{**film, "UserData": "x"}],
            "year past any number": [{**film, "ProductionYear": float("inf")}],
            "season past any number": [{**episode, "ParentIndexNumber": float("inf")}],
            "play past the calendar": [
                {**film, "UserData": user_data(Played=True, LastPlayedDate="9999-12-31T23:30:00Z")}
            ],
            "play before it": [
                {
                    **film,
                    "UserData": user_data(Played=True, LastPlayedDate="0001-01-01T00:30:00+01:00"),
                }
            ],
        }
        for case, rows in cases.items():
            with self.subTest(case):
                found = entries(*rows)

                self.assertTrue(all(isinstance(entry.title, str) for entry in found))

    def test_a_file_that_is_not_a_library_reads_as_nothing(self):
        files = [
            b"Date,Name,Year\n2023-11-01,Parasite,2019\n",
            b"<myanimelist></myanimelist>",
            b'{"movies": [{"title": "Heat"}]}',
            b'[{"title": "Heat"}]',
            b"",
        ]

        for body in files:
            with self.subTest(body=body[:24]):
                self.assertIsNone(source("jellyfin").entries(io.BytesIO(body)))
