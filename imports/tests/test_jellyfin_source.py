"""Reading what a media server knows about a library into what this catalogue keeps.

A dump is not an export. Nobody built it for handing to a third party: it is the
answer a Jellyfin server gives when a member asks it, on their own network, for
everything it holds, saved out of a browser and uploaded here. So the rows below
are library rows — a film, a show, and one row per episode of it — and most of
what is pinned here is the distance between that and an entry: a thousand
episodes arriving as a handful of seasons, a star standing in for the watchlist a
media server has no notion of, a grade out of ten becoming one out of five.

The counting is the part worth guarding. How far a member got into a season is
reached here by counting rows rather than read off a field, and a miscount is the
kind of thing that looks right until a season a member abandoned at nineteen of
twenty-six is filed as finished.
"""

import io
import json

from django.test import SimpleTestCase, override_settings
from django.utils import timezone

from connectors.plugin_payload import read
from imports.sources import MOVIE, SOURCE_CHOICES, TV, WATCHED, WATCHLIST, source


def user_data(**changes) -> dict:
    """What the server records about this member and this row."""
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
    """A season's own row, which is where the count of its episodes is stated."""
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
    """The answer as the server wraps it, count and all."""
    body = {"Items": list(items), "TotalRecordCount": len(items), "StartIndex": 0}
    return io.BytesIO(json.dumps(body).encode())


def entries(*items) -> list:
    return source("jellyfin").entries(dump(*items))


def by_title(found) -> dict:
    return {entry.title: entry for entry in found}


class RegistryTests(SimpleTestCase):
    def test_the_source_is_both_offered_and_readable(self):
        # Two lists that happened to agree is how a source ends up offered in the
        # picker and unreadable by the pipeline.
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
        # A media server holds what a member already has, so the nearest thing
        # to an intention it records is a star.
        found = entries(movie_row("1" * 32, "Heat", IsFavorite=True))

        self.assertEqual(found[0].shelf, WATCHLIST)

    def test_a_film_played_and_starred_stays_watched(self):
        # The star then says the member liked it, not that they have still to
        # get to it.
        found = entries(movie_row("2" * 32, "Heat", Played=True, IsFavorite=True))

        self.assertEqual(found[0].shelf, WATCHED)

    def test_a_film_the_member_never_touched_is_left_out(self):
        # A library is mostly things nobody has opened. Filing every one of them
        # as something to review would bury the rows that say anything.
        self.assertEqual(entries(movie_row("3" * 32, "Heat")), [])

    def test_a_grade_out_of_ten_arrives_out_of_five(self):
        found = entries(
            movie_row("4" * 32, "Heat", Played=True, Rating=9.0),
            movie_row("5" * 32, "Casino", Played=True, Rating=0.0),
        )

        graded, ungraded = found
        self.assertEqual(graded.rating, 4.5)
        # Zero is no grade given rather than the lowest one.
        self.assertIsNone(ungraded.rating)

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
        # 22:14 UTC is a quarter past midnight the next day in Paris, which is
        # the day the member would name — and not the one the stamp spells out.
        found = entries(
            movie_row("7" * 32, "Heat", Played=True, LastPlayedDate="2026-08-21T22:14:07.1234567Z")
        )

        self.assertEqual(found[0].watched_date.isoformat(), "2026-08-22")

    @override_settings(TIME_ZONE="Europe/Paris")
    def test_a_dump_dates_a_play_the_day_the_live_connection_does(self):
        """One play reaches this server by two roads, and both must call it one day.

        A member walks both: the hook arrives the evening it happens, the dump is
        uploaded weeks later and names the same play again. Reading the one stamp
        two ways would file that play under two days, so the day is spelled out on
        each road rather than one road being asked to agree with the other.
        """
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
        # A hand-edited cell carrying no hour states no timezone either, and
        # reading one as midnight in UTC would walk it back a day west of London.
        found = entries(movie_row("8" * 32, "Heat", Played=True, LastPlayedDate="2026-08-21"))

        self.assertEqual(found[0].watched_date.isoformat(), "2026-08-21")


class SeasonTests(SimpleTestCase):
    """Episodes, which this catalogue keeps standings at the season above."""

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
        # The count is season-local, so what it is counted against has to be the
        # season and not the series. The numbers on the row name the series —
        # a media server keeps none for a season — and this figure is the only
        # thing that says which part of it three watched episodes belong to.
        found = entries(
            series_row("0" * 32, "Breaking Bad"),
            episode_row("a" * 32, "0" * 32, "Ozymandias", season=5, number=14, Played=True),
        )

        self.assertEqual(found[0].season_number, 5)
        self.assertEqual(found[0].ids, {"tmdb": "1396"})

    def test_a_season_says_which_of_its_episodes_were_played(self):
        # A count alone is read downstream as the first so many of the season. A
        # member who kept the last three episodes on disk and watched all three
        # would have the first three ticked off instead — three they never saw
        # logged, three they did not recorded, and a progress bar that reads
        # plausibly enough that nobody ever checks it.
        found = entries(
            series_row("0" * 32, "Breaking Bad"),
            episode_row("a" * 32, "0" * 32, "Ozymandias", season=5, number=14, Played=True),
            episode_row("b" * 32, "0" * 32, "Granite State", season=5, number=15, Played=True),
            episode_row("c" * 32, "0" * 32, "Felina", season=5, number=16),
        )

        self.assertEqual(found[0].episode_numbers, (14, 15))

    def test_a_season_whose_episodes_are_unnumbered_falls_back_to_the_count(self):
        # Named episodes are only worth more than a count when there is a name
        # for every one of them; short of that the count is the honest answer.
        found = entries(
            series_row("0" * 32, "Breaking Bad"),
            episode_row("a" * 32, "0" * 32, "Ozymandias", season=5, number=14, Played=True),
            episode_row("b" * 32, "0" * 32, "?", season=5, number=None, Played=True),
        )

        self.assertEqual(found[0].episode_numbers, ())
        self.assertEqual(found[0].episodes_watched, 2)

    def test_an_episode_that_cannot_say_which_season_it_is_says_nothing_at_all(self):
        # Jellyfin leaves the season off a file it could not place. Folded under
        # no season, such a row lands on the series rather than on a season of
        # it — and one unplaceable file then declares a whole series watched and
        # sweeps every episode of it.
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
        # Starring one episode says something about that episode. Read as an
        # intention it put a whole season the member had never started onto their
        # watchlist — which is what a library full of stars looked like on the
        # import page: rows and rows of things they had never seen.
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
        # The intention has not been taken away, it has been put where a member
        # expresses one: on the show.
        found = entries(series_row("0" * 32, "Breaking Bad", IsFavorite=True))

        self.assertEqual(found[0].shelf, WATCHLIST)

    def test_the_season_says_how_many_episodes_it_holds_and_the_count_is_read_off_it(self):
        # What arrives from a fetch is the episodes the member *played*, so a
        # season counted by its rows would be one that always looked finished.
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
        # A count above its own total is a season more than finished, which is
        # not a thing. Whatever the row says, what was seen was seen.
        found = entries(
            series_row("0" * 32, "Breaking Bad"),
            season_row("0" * 32, number=5, episodes=1),
            episode_row("a" * 32, "0" * 32, "Ozymandias", season=5, number=14, Played=True),
            episode_row("b" * 32, "0" * 32, "Felina", season=5, number=16, Played=True),
        )

        self.assertEqual((found[0].episodes_watched, found[0].episodes_total), (2, 2))

    def test_a_dump_with_no_season_rows_still_counts_its_episodes(self):
        # The other road to this reader: a file a member saved out of their own
        # browser, which carries every episode and no season rows at all.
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
        # The catalogue numbers live on the show's own row; a dump of nothing but
        # episodes has only the name each of them repeats.
        found = entries(
            series_row("0" * 32, "Breaking Bad", ids={"Tmdb": "1396", "TVDB": "81189"}),
            episode_row("a" * 32, "0" * 32, "Ozymandias", season=5, number=14, Played=True),
        )

        self.assertEqual(found[0].title, "Breaking Bad")
        self.assertEqual(found[0].year, 2008)
        self.assertEqual(found[0].ids, {"tmdb": "1396", "tvdb": "81189"})

    @override_settings(TIME_ZONE="Europe/Paris")
    def test_the_season_is_dated_by_its_last_episode_and_not_its_first(self):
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
        # A re-import lands on these references to find what it already wrote,
        # and a season has no identifier of its own to lean on.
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
        # Whoever saved the file may have pulled the list out of the envelope,
        # and the difference says nothing about what the library holds.
        rows = [movie_row("9a8b7c6d5e4f30211223344556677889", "The Matrix", Played=True)]
        bare = io.BytesIO(json.dumps(rows).encode())

        self.assertEqual(len(source("jellyfin").entries(bare)), 1)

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
