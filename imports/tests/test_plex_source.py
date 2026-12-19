"""Reading what a worker fetched off a member's Plex into entries."""

import datetime
import io
import json

from django.test import SimpleTestCase, override_settings

from imports.sources import MOVIE, TV, WATCHED, WATCHLIST, source
from imports.sources.ledger import CROWDED_DAY

# 2024-03-02 21:00 UTC, the same evening in Paris.
EVENING = 1709413200
DAY = 86400
MARCH_2 = datetime.date(2024, 3, 2)


def film(key="10", **fields):
    row = {
        "ratingKey": key,
        "type": "movie",
        "title": "Heat",
        "year": 1995,
        "Guid": [{"id": "imdb://tt0113277"}, {"id": "tmdb://949"}],
    }
    row.update(fields)
    return row


def show(key="20", **fields):
    row = {
        "ratingKey": key,
        "type": "show",
        "title": "The Wire",
        "year": 2002,
        "Guid": [{"id": "tvdb://79126"}, {"id": "tmdb://1438"}],
    }
    row.update(fields)
    return row


def episode(season, number, *, show_key="20", **fields):
    row = {
        "ratingKey": f"{show_key}{season}{number}",
        "type": "episode",
        "grandparentRatingKey": show_key,
        "grandparentTitle": "The Wire",
        "parentIndex": season,
        "index": number,
        "viewCount": 1,
        "lastViewedAt": EVENING,
    }
    row.update(fields)
    return row


def server(server_id="srv", *, movies=(), shows=(), episodes=(), history=None):
    return {
        "id": server_id,
        "name": "Living room",
        "movies": list(movies),
        "shows": list(shows),
        "episodes": list(episodes),
        "history": history,
    }


def read(*servers, watchlist=None):
    body = json.dumps({"servers": list(servers), "watchlist": watchlist}).encode()
    return source("plex").entries(io.BytesIO(body))


def by_kind(entries, kind):
    return [entry for entry in entries if entry.kind == kind]


@override_settings(TIME_ZONE="Europe/Paris")
class PlexFilmTests(SimpleTestCase):
    def test_a_film_played_three_times_is_its_last_viewing_dated(self):
        # Undated viewings beside a dated one are never kept here: only the last one comes across.
        (entry,) = read(server(movies=[film(viewCount=3, lastViewedAt=EVENING)]))

        self.assertEqual(entry.kind, MOVIE)
        self.assertEqual(entry.shelf, WATCHED)
        self.assertEqual(entry.ids, {"imdb": "tt0113277", "tmdb": "949"})
        self.assertEqual(entry.viewings, (("srv:10:2024-03-02", MARCH_2),))

    def test_reading_again_after_another_play_adds_one_viewing(self):
        (before,) = read(server(movies=[film(viewCount=1, lastViewedAt=EVENING)]))
        (after,) = read(server(movies=[film(viewCount=2, lastViewedAt=EVENING + 9 * DAY)]))

        self.assertEqual(before.viewings, (("srv:10:2024-03-02", MARCH_2),))
        self.assertEqual([ref for ref, _day in after.viewings], ["srv:10:2024-03-11"])

    def test_a_grade_is_out_of_five(self):
        (entry,) = read(server(movies=[film(viewCount=1, lastViewedAt=EVENING, userRating=7.0)]))

        self.assertEqual(entry.rating, 3.5)

    def test_a_film_graded_and_never_played_is_watched_undated(self):
        (entry,) = read(server(movies=[film(userRating=8)]))

        self.assertEqual(entry.shelf, WATCHED)
        self.assertEqual(entry.viewings, ())
        self.assertEqual(entry.rating, 4.0)

    def test_a_film_nobody_touched_says_nothing(self):
        self.assertEqual(read(server(movies=[film()])), [])

    def test_the_owners_history_dates_every_play(self):
        plays = [
            {"historyKey": "/status/sessions/history/5", "type": "movie", "ratingKey": "10",
             "viewedAt": EVENING - 30 * DAY},
            {"historyKey": "/status/sessions/history/9", "type": "movie", "ratingKey": "10",
             "viewedAt": EVENING},
        ]  # fmt: skip

        (entry,) = read(server(movies=[film(viewCount=3, lastViewedAt=EVENING)], history=plays))

        self.assertEqual(
            entry.viewings,
            (
                ("srv:h5", datetime.date(2024, 2, 1)),
                ("srv:h9", MARCH_2),
            ),
        )

    def test_a_play_of_a_film_gone_from_the_library_is_still_a_viewing(self):
        plays = [{"historyKey": "/status/sessions/history/3", "type": "movie",
                  "ratingKey": "99", "title": "Ronin", "viewedAt": EVENING}]  # fmt: skip

        (entry,) = read(server(history=plays))

        self.assertEqual(entry.title, "Ronin")
        self.assertEqual(entry.viewings, (("srv:h3", MARCH_2),))

    def test_one_film_on_two_servers_is_one_title(self):
        (entry,) = read(
            server("a", movies=[film("10", viewCount=1, lastViewedAt=EVENING)]),
            server("b", movies=[film("77", viewCount=1, lastViewedAt=EVENING + DAY)]),
        )

        self.assertEqual(
            [ref for ref, _day in entry.viewings], ["a:10:2024-03-02", "b:77:2024-03-03"]
        )

    def test_a_film_plex_could_not_match_is_named_by_its_title(self):
        for title, year in (("Heat", 1995), ("Heat (1995)", None)):
            with self.subTest(title=title):
                (entry,) = read(
                    server(
                        movies=[
                            film(Guid=[], title=title, year=year, viewCount=1, lastViewedAt=EVENING)
                        ]
                    )
                )

                self.assertEqual((entry.title, entry.year, entry.ids), ("Heat", 1995, {}))

    def test_a_library_marked_played_in_one_sitting_arrives_undated(self):
        movies = [
            film(str(n), title=f"Film {n}", Guid=[], viewCount=1, lastViewedAt=EVENING)
            for n in range(CROWDED_DAY + 1)
        ]

        entries = read(server(movies=movies))

        self.assertTrue(all(entry.viewings[0][1] is None for entry in entries))
        self.assertEqual({entry.recorded_on for entry in entries}, {MARCH_2})

    def test_something_that_is_not_a_payload_is_not_read(self):
        for body in (b"[]", b'{"Items": []}', b"nope"):
            with self.subTest(body=body):
                self.assertIsNone(source("plex").entries(io.BytesIO(body)))


@override_settings(TIME_ZONE="Europe/Paris")
class PlexSeriesTests(SimpleTestCase):
    def test_episodes_fold_into_their_season_under_the_series_numbers(self):
        entries = read(
            server(
                shows=[show()],
                episodes=[episode(1, 1), episode(1, 2, lastViewedAt=EVENING + DAY)],
            )
        )

        (season,) = by_kind(entries, TV)
        self.assertEqual(season.title, "The Wire")
        self.assertEqual(season.ids, {"tvdb": "79126", "tmdb": "1438"})
        self.assertEqual(season.season_number, 1)
        self.assertEqual(season.episode_days, ((1, MARCH_2), (2, datetime.date(2024, 3, 3))))

    def test_the_history_gives_an_episode_the_day_it_was_first_seen(self):
        first = {"type": "episode", "grandparentRatingKey": "20", "parentIndex": 1,
                 "index": 1, "viewedAt": EVENING - 10 * DAY}  # fmt: skip

        (season,) = by_kind(
            read(server(shows=[show()], episodes=[episode(1, 1)], history=[first])), TV
        )

        self.assertEqual(season.episode_days, ((1, datetime.date(2024, 2, 21)),))

    def test_grades_land_on_the_episode_and_on_the_series(self):
        entries = read(server(shows=[show(userRating=10)], episodes=[episode(2, 3, userRating=6)]))

        season = next(entry for entry in entries if entry.season_number == 2)
        series = next(entry for entry in entries if entry.season_number is None)
        self.assertEqual(season.episode_ratings, ((3, 3.0),))
        self.assertEqual(series.rating, 5.0)

    def test_an_episode_whose_series_is_not_in_the_library_is_named_by_title(self):
        for named, expected in (
            ("The Wire", ("The Wire", None)),
            ("Battlestar Galactica (2003)", ("Battlestar Galactica", 2003)),
        ):
            with self.subTest(named=named):
                row = episode(1, 1, show_key="404", grandparentTitle=named)
                (season,) = by_kind(read(server(episodes=[row])), TV)

                self.assertEqual((season.title, season.year, season.ids), (*expected, {}))

    def test_namesakes_told_apart_by_a_year_in_the_title_stay_apart(self):
        rows = [
            episode(1, 1, show_key="404", grandparentTitle="V"),
            episode(1, 1, show_key="405", grandparentTitle="V (2009)"),
            episode(1, 1),
        ]
        library = [show(title="Battlestar Galactica (2003)", year=2004, Guid=[])]

        seasons = by_kind(read(server(shows=library, episodes=rows)), TV)

        self.assertEqual(
            sorted((s.title, s.year or 0) for s in seasons),
            [("Battlestar Galactica", 2004), ("V", 0), ("V", 2009)],
        )


@override_settings(TIME_ZONE="Europe/Paris")
class PlexWatchlistTests(SimpleTestCase):
    def test_the_watchlist_is_something_to_watch(self):
        entries = read(
            server(),
            watchlist=[
                {"type": "movie", "title": "Ronin", "year": 1998},
                {"type": "show", "title": "Treme", "year": 2010},
                {"type": "season", "title": "Treme, season 2"},
            ],
        )

        self.assertEqual(
            sorted((entry.title, entry.shelf) for entry in entries),
            [("Ronin", WATCHLIST), ("Treme", WATCHLIST)],
        )

    def test_a_film_on_the_watchlist_and_already_played_is_watched(self):
        # The watchlist may name it without the catalogue numbers the server has.
        (entry,) = read(
            server(movies=[film(viewCount=1, lastViewedAt=EVENING)]),
            watchlist=[{"type": "movie", "title": "heat", "year": 1995}],
        )

        self.assertEqual(entry.shelf, WATCHED)


@override_settings(TIME_ZONE="Europe/Paris")
class PlexHostileTests(SimpleTestCase):
    """What a server somebody else runs can send, and what it may cost here."""

    def test_a_play_count_past_belief_costs_one_viewing(self):
        (entry,) = read(server(movies=[film(viewCount=10**6, lastViewedAt=EVENING)]))

        self.assertEqual(entry.viewings, (("srv:10:2024-03-02", MARCH_2),))

    def test_one_film_in_two_libraries_of_a_server_is_counted_once(self):
        # Plex keeps what was watched per film, so an HD and a 4K copy both say two.
        (entry,) = read(
            server(
                movies=[
                    film("10", viewCount=2, lastViewedAt=EVENING),
                    film("11", viewCount=2, lastViewedAt=EVENING),
                    film("10", viewCount=2, lastViewedAt=EVENING),
                ]
            )
        )

        self.assertEqual(entry.viewings, (("srv:10:2024-03-02", MARCH_2),))

    def test_an_owners_evening_is_counted_once_for_the_catch_up_rule(self):
        # The history and the library both say each of these was played tonight.
        episodes = [episode(1, number) for number in range(1, 17)]
        history = [
            {"type": "episode", "grandparentRatingKey": "20", "parentIndex": 1,
             "index": number, "viewedAt": EVENING}
            for number in range(1, 17)
        ]  # fmt: skip

        (season,) = by_kind(read(server(shows=[show()], episodes=episodes, history=history)), TV)

        self.assertTrue(all(day == MARCH_2 for _number, day in season.episode_days))

    def test_a_series_watched_and_on_the_watchlist_is_not_still_to_watch(self):
        entries = read(
            server(shows=[show()], episodes=[episode(1, 1)]),
            watchlist=[{"type": "show", "title": "The Wire", "year": 2002}],
        )

        self.assertFalse([entry for entry in entries if entry.shelf == WATCHLIST])

    def test_a_grade_below_half_a_star_is_no_grade(self):
        (entry,) = read(server(movies=[film(viewCount=1, lastViewedAt=EVENING, userRating=0.4)]))

        self.assertIsNone(entry.rating)

    def test_a_play_of_a_film_gone_from_the_library_keeps_its_year(self):
        plays = [{"historyKey": "/status/sessions/history/3", "type": "movie", "ratingKey": "99",
                  "title": "Ronin", "originallyAvailableAt": "1998-09-25",
                  "viewedAt": EVENING}]  # fmt: skip

        (entry,) = read(server(history=plays))

        self.assertEqual(entry.year, 1998)


def account_item(plex_id, kind, title, *, year=None, index=None, season=None, show=None):
    item = {"id": plex_id, "type": kind, "title": title, "year": year, "index": index}
    if season is not None:
        item["parent"] = {"index": season}
    if show is not None:
        item["grandparent"] = {"id": show[0], "title": show[1], "year": show[2]}
    return item


SLOW_HORSES = ("5e16show", "Slow Horses", 2022)
CATALOGUE = {
    "5e16show": [{"id": "imdb://tt5875444"}, {"id": "tmdb://95480"}, {"id": "tvdb://372264"}],
    "5d77mono": [{"id": "imdb://tt0119698"}, {"id": "tmdb://128"}],
    "5d77mach": [{"id": "imdb://tt0361862"}, {"id": "tmdb://4553"}],
}


def read_account(*, history=(), reviews=(), ratings=(), watchlist=None, servers=()):
    body = json.dumps(
        {
            "servers": list(servers),
            "watchlist": watchlist,
            "account": {"history": list(history), "reviews": list(reviews),
                        "ratings": list(ratings)},
            "catalogue": CATALOGUE,
        }
    ).encode()  # fmt: skip
    return source("plex").entries(io.BytesIO(body))


@override_settings(TIME_ZONE="Europe/Paris")
class PlexAccountTests(SimpleTestCase):
    """What the member marked on plex.tv itself, with no server behind it."""

    def test_a_film_marked_watched_is_a_dated_viewing_named_by_the_catalogue(self):
        (entry,) = read_account(
            history=[{"id": "h1", "date": "2024-03-02T21:00:00.000Z",
                      "item": account_item("5d77mach", "movie", "The Machinist", year=2004)}]
        )  # fmt: skip

        self.assertEqual(entry.ids, {"imdb": "tt0361862", "tmdb": "4553"})
        self.assertEqual(entry.viewings, (("account:h1", MARCH_2),))

    def test_episodes_land_on_their_season_under_the_series_numbers(self):
        entries = read_account(
            history=[
                {"id": "h2", "date": "2024-03-02T21:00:00Z",
                 "item": account_item("ep2", "episode", "Last Stop", index=1, season=2,
                                      show=SLOW_HORSES)},
                {"id": "h3", "date": "2024-03-03T21:00:00Z",
                 "item": account_item("ep3", "episode", "From Upshott", index=2, season=2,
                                      show=SLOW_HORSES)},
            ]
        )  # fmt: skip

        (season,) = by_kind(entries, TV)
        self.assertEqual((season.title, season.season_number), ("Slow Horses", 2))
        self.assertEqual(season.ids["tmdb"], "95480")
        self.assertEqual(season.episode_days, ((1, MARCH_2), (2, datetime.date(2024, 3, 3))))

    def test_a_whole_season_marked_watched_is_the_whole_season(self):
        season, show = read_account(
            history=[{"id": "h4", "date": "2024-03-02T21:00:00Z",
                      "item": account_item("s1", "season", "Season 1", index=1,
                                           show=SLOW_HORSES)},
                     {"id": "h3", "date": "2024-03-01T21:00:00Z",
                      "item": account_item("ep1", "episode", "Failure's Contagious", index=1,
                                           season=1, show=SLOW_HORSES)}],
            ratings=[{"id": "g3", "rating": 8,
                      "item": account_item("5e16show", "show", "Slow Horses", year=2022)},
                     {"id": "g4", "rating": 6,
                      "item": account_item("ep2", "episode", "Dead Weight", index=2,
                                           season=1, show=SLOW_HORSES)}],
        )  # fmt: skip

        self.assertEqual((season.shelf, season.season_number), (WATCHED, 1))
        self.assertEqual((season.episode_numbers, season.watched_date), ((), MARCH_2))
        # Every episode of it, the one seen before on its own day.
        self.assertTrue(season.whole)
        self.assertEqual(season.episode_days, ((1, datetime.date(2024, 3, 1)),))
        # One season seen says nothing of the rest: the series keeps its grade, not watched.
        self.assertEqual((show.shelf, show.rating), ("", 4.0))

    def test_a_whole_season_is_named_by_its_series_as_plex_files_it(self):
        season = {"id": "s1", "type": "season", "title": "Season 1", "index": 1,
                  "parent": {"id": "5e16show", "title": "Slow Horses", "year": 2022},
                  "grandparent": {"id": "", "title": "", "year": None}}  # fmt: skip

        (entry,) = read_account(history=[{"id": "h", "date": "2024-03-02T21:00:00Z",
                                          "item": season}])  # fmt: skip

        self.assertEqual(
            (entry.title, entry.year, entry.ids["tmdb"]), ("Slow Horses", 2022, "95480")
        )

    def test_a_review_brings_its_grade_its_words_and_its_spoiler(self):
        (entry,) = read_account(
            reviews=[{"id": "r1", "date": "2024-03-02T21:00:00Z", "rating": 10,
                      "message": "Testeeeeee", "spoiler": True,
                      "item": account_item("5d77mono", "movie", "Princess Mononoke",
                                           year=1997)}]
        )  # fmt: skip

        self.assertEqual((entry.shelf, entry.rating), (WATCHED, 5.0))
        self.assertEqual((entry.review, entry.spoiler), ("Testeeeeee", True))
        # Never seen on Plex: the day it was graded dates the entry.
        self.assertEqual(entry.recorded_on, datetime.date(2024, 3, 2))

    def test_an_older_grade_among_the_reviews_does_not_replace_the_one_standing(self):
        mononoke = account_item("5d77mono", "movie", "Princess Mononoke", year=1997)
        (entry,) = read_account(
            ratings=[{"id": "g1", "date": "2024-03-02T21:00:00Z", "rating": 9, "item": mononoke}],
            reviews=[{"id": "g0", "date": "2024-01-02T21:00:00Z", "rating": 6, "item": mononoke}],
        )

        self.assertEqual(entry.rating, 4.5)

    def test_a_grade_alone_lands_on_the_episode_or_the_title(self):
        entries = read_account(
            ratings=[
                {"id": "g1", "rating": 6,
                 "item": account_item("ep2", "episode", "Last Stop", index=1, season=2,
                                      show=SLOW_HORSES)},
                {"id": "g2", "rating": 8,
                 "item": account_item("5d77mach", "movie", "The Machinist", year=2004)},
            ]
        )  # fmt: skip

        film = next(entry for entry in entries if entry.kind == MOVIE)
        season = next(entry for entry in entries if entry.season_number == 2)
        self.assertEqual(film.rating, 4.0)
        self.assertEqual(season.episode_ratings, ((1, 3.0),))

    def test_an_episodes_review_keeps_its_grade_and_not_its_words(self):
        entries = read_account(
            reviews=[{"id": "r2", "date": "2024-03-02T21:00:00Z", "rating": 4,
                      "message": "Meh", "spoiler": False,
                      "item": account_item("ep2", "episode", "Last Stop", index=1, season=2,
                                           show=SLOW_HORSES)}]
        )  # fmt: skip

        (season,) = by_kind(entries, TV)
        self.assertEqual((season.episode_ratings, season.review), (((1, 2.0),), ""))

    def test_the_watchlist_is_named_by_the_catalogue_too(self):
        (entry,) = read_account(
            watchlist=[{"type": "movie", "title": "The Machinist", "year": 2004,
                        "ratingKey": "5d77mach"}]
        )  # fmt: skip

        self.assertEqual((entry.shelf, entry.ids["tmdb"]), (WATCHLIST, "4553"))

    def test_a_film_watched_on_the_account_and_on_a_server_is_one_title(self):
        # The account lists a server's play too: on the same day it is that play.
        for played, viewings in ((EVENING + DAY, 2), (EVENING, 1)):
            with self.subTest(played=played):
                (entry,) = read_account(
                    history=[{"id": "h1", "date": "2024-03-02T21:00:00Z",
                              "item": account_item("5d77mach", "movie", "The Machinist",
                                                   year=2004)}],
                    servers=[server(movies=[film("10", title="The Machinist", year=2004,
                                                 Guid=[{"id": "tmdb://4553"}], viewCount=1,
                                                 lastViewedAt=played)])],
                )  # fmt: skip

                self.assertEqual(len(entry.viewings), viewings)

    def test_the_account_dates_a_play_a_server_counts_and_keeps_its_own_rewatches(self):
        def history(*days):
            return [{"id": f"h{n}", "date": f"2024-03-0{day}T21:00:00Z",
                     "item": account_item("5d77mach", "movie", "The Machinist", year=2004)}
                    for n, day in enumerate(days)]  # fmt: skip

        machinist = film("10", title="The Machinist", year=2004, Guid=[{"id": "tmdb://4553"}],
                         viewCount=2, lastViewedAt=EVENING + DAY)  # fmt: skip
        (shared,) = read_account(history=history(1, 3), servers=[server(movies=[machinist])])
        (alone,) = read_account(history=history(3, 3))

        days = sorted(day for _ref, day in shared.viewings)
        self.assertEqual(days, [datetime.date(2024, 3, 1), datetime.date(2024, 3, 3)])
        self.assertEqual(len(alone.viewings), 2)

    def test_a_whole_season_marked_on_a_catch_up_day_is_undated_like_the_rest(self):
        films = [
            {"id": f"h{n}", "date": "2024-03-02T21:00:00Z",
             "item": account_item(f"f{n}", "movie", f"Film {n}", year=1990)}
            for n in range(CROWDED_DAY + 1)
        ]  # fmt: skip
        marked = account_item("s1", "season", "Season 1", index=1, show=SLOW_HORSES)
        season = {"id": "hs", "date": "2024-03-02T21:00:00Z", "item": marked}

        entries = read_account(history=[*films, season])

        (whole,) = by_kind(entries, TV)
        self.assertIsNone(whole.watched_date)
