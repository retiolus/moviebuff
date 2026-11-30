"""Reading a Trakt export: the archive, and the entries it folds into.

The records follow the shape of Trakt's API answers, one file per endpoint and page.
"""

import datetime
import io
import json
import zipfile
from unittest.mock import patch

from django.test import SimpleTestCase, override_settings

from connectors import trakt_export
from connectors.archives import Encrypted, TooLarge
from connectors.trakt_export import read_archive
from imports.sources import Refused, trakt
from imports.sources.ledger import CROWDED_DAY
from lists.models import Visibility


def archive(files, folder=""):
    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w") as zf:
        for name, records in files.items():
            body = records if isinstance(records, str) else json.dumps(records)
            zf.writestr(f"{folder}{name}", body)
    buffer.seek(0)
    return buffer


def locked(files):
    """Return a zip whose first file says it is encrypted, as a password-protected one does."""
    raw = bytearray(archive(files).getvalue())
    for signature, offset in ((b"PK\x03\x04", 6), (b"PK\x01\x02", 8)):
        raw[raw.index(signature) + offset] |= 0x01
    return io.BytesIO(bytes(raw))


def film(number, title="Heat", year=1995, tmdb=949):
    return {"title": title, "year": year, "ids": {"trakt": number, "tmdb": tmdb, "imdb": "tt1"}}


def show(number, title="Severance", year=2022, tmdb=95396):
    return {
        "title": title,
        "year": year,
        "ids": {"trakt": number, "tmdb": tmdb, "imdb": "tt2", "tvdb": 371980},
    }


def watched_film(play, at, work=None):
    return {
        "id": play,
        "watched_at": at,
        "action": "watch",
        "type": "movie",
        "movie": work or film(1),
    }


def watched_episode(play, at, season, number, work=None):
    return {
        "id": play,
        "watched_at": at,
        "action": "watch",
        "type": "episode",
        "episode": {"season": season, "number": number, "title": "", "ids": {"trakt": play}},
        "show": work or show(7),
    }


def entries(files):
    return {entry.source_ref: entry for entry in trakt.read(archive(files))}


class ArchiveTests(SimpleTestCase):
    def test_the_pages_of_one_endpoint_are_read_back_in_order(self):
        pages = {
            f"watched-history-{page}.json": [watched_film(page, "2024-01-02T20:00:00.000Z")]
            for page in (10, 2, 9, 1, 3, 8, 4, 7, 5, 6)
        }

        export = read_archive(archive(pages))

        self.assertEqual([row["id"] for row in export.of("watched-history")], list(range(1, 11)))

    def test_a_list_whose_slug_ends_in_a_number_is_not_taken_for_a_page(self):
        lists = [{"name": "Top 10", "ids": {"trakt": 5, "slug": "top-10"}}]
        export = read_archive(
            archive(
                {
                    "lists-lists.json": lists,
                    "lists-list-5-top-10.json": [{"type": "movie", "movie": film(1)}],
                }
            )
        )

        self.assertEqual(len(export.list_items[5]), 1)

    def test_an_archive_packed_again_inside_a_folder_is_still_read(self):
        export = read_archive(
            archive({"ratings-movies.json": [{"rating": 8, "movie": film(1)}]}, folder="trakt/")
        )

        self.assertEqual(len(export.of("ratings-movies")), 1)

    def test_an_export_trakt_could_not_finish_says_so(self):
        export = read_archive(
            archive({"ratings-movies.json": [], "_errors.json": [{"endpoint": "users/x/history"}]})
        )

        self.assertTrue(export.partial)

    def test_a_zip_holding_none_of_the_files_is_not_an_export(self):
        self.assertIsNone(read_archive(archive({"diary.csv": "Name,Year\n"})))
        self.assertIsNone(read_archive(io.BytesIO(b"not a zip")))

    def test_a_locked_archive_says_so(self):
        with self.assertRaises(Encrypted):
            read_archive(locked({"ratings-movies.json": []}))

    def test_an_archive_unpacking_past_the_cap_is_refused(self):
        files = {"ratings-movies.json": [{"rating": 8, "movie": film(1)}]}

        with patch.object(trakt_export, "MAX_UNCOMPRESSED_BYTES", 10), self.assertRaises(TooLarge):
            read_archive(archive(files))

    def test_a_page_that_is_not_an_array_is_skipped(self):
        export = read_archive(
            archive(
                {
                    "watched-history-1.json": {"error": "server_error"},
                    "watched-history-2.json": "[" * 100_000,
                    "watched-history-3.json": [watched_film(3, "2024-01-02T20:00:00.000Z")],
                }
            )
        )

        self.assertEqual(len(export.of("watched-history")), 1)

    def test_only_the_files_asked_for_are_parsed(self):
        export = read_archive(
            archive(
                {
                    "watched-history.json": [watched_film(1, "2024-01-02T20:00:00.000Z")],
                    "lists-lists.json": [],
                }
            ),
            names=("lists-lists",),
        )

        self.assertEqual(export.of("watched-history"), [])


@override_settings(TIME_ZONE="Europe/Paris")
class FilmTests(SimpleTestCase):
    def test_every_viewing_of_a_film_is_kept_under_its_own_number(self):
        found = entries(
            {
                "watched-history.json": [
                    watched_film(22, "2021-11-09T20:00:00.000Z"),
                    watched_film(11, "2021-10-29T20:00:00.000Z"),
                ]
            }
        )["movie:1"]

        self.assertEqual(
            found.viewings,
            (("11", datetime.date(2021, 10, 29)), ("22", datetime.date(2021, 11, 9))),
        )
        self.assertTrue(found.rewatch)
        self.assertEqual(found.watched_date, datetime.date(2021, 10, 29))
        self.assertEqual(found.ids, {"tmdb": "949", "imdb": "tt1"})

    def test_a_viewing_late_in_the_evening_is_dated_in_the_servers_time_zone(self):
        found = entries({"watched-history.json": [watched_film(1, "2024-03-01T23:30:00.000Z")]})

        self.assertEqual(found["movie:1"].viewings, (("1", datetime.date(2024, 3, 2)),))

    def test_a_viewing_logged_on_the_release_date_keeps_that_day(self):
        # Midnight UTC would fall on the eve of the release in a western zone.
        with override_settings(TIME_ZONE="America/New_York"):
            found = entries({"watched-history.json": [watched_film(1, "2025-11-26T00:00:00.000Z")]})

        self.assertEqual(found["movie:1"].viewings, (("1", datetime.date(2025, 11, 26)),))

    def test_the_viewings_of_a_day_somebody_caught_their_account_up_have_no_date(self):
        caught_up = [
            watched_film(play, "2015-03-05T22:03:00.000Z", film(play, tmdb=play))
            for play in range(1, CROWDED_DAY + 2)
        ]
        binge = [
            watched_film(100 + play, "2015-03-06T20:00:00.000Z", film(100 + play, tmdb=100 + play))
            for play in range(CROWDED_DAY)
        ]

        graded = {"rating": 8, "rated_at": "2024-10-14T19:56:58.000Z", "type": "movie"}
        found = entries(
            {
                "watched-history.json": caught_up + binge,
                "ratings-movies.json": [{**graded, "movie": film(1)}],
            }
        )

        self.assertEqual(found["movie:1"].viewings, (("1", None),))
        # Too crowded to date a viewing, it is still the day the film was marked seen.
        self.assertEqual(found["movie:1"].recorded_on, datetime.date(2015, 3, 5))
        self.assertEqual(found["movie:100"].viewings, (("100", datetime.date(2015, 3, 6)),))

    def test_a_grade_is_halved_onto_this_scale_and_a_graded_film_counts_as_seen(self):
        rated = {"rating": 7, "rated_at": "2024-10-14T19:56:58.000Z", "type": "movie"}
        found = entries({"ratings-movies.json": [{**rated, "movie": film(1)}]})["movie:1"]

        self.assertEqual(found.rating, 3.5)
        self.assertEqual(found.shelf, "watched")
        self.assertEqual(found.viewings, ())
        self.assertEqual(found.recorded_on, datetime.date(2024, 10, 14))

    def test_a_film_only_on_the_watchlist_is_one_to_watch_and_a_seen_one_is_not(self):
        found = entries(
            {
                "watched-history.json": [watched_film(1, "2024-01-01T20:00:00.000Z")],
                "lists-watchlist.json": [
                    {"listed_at": "2010-01-01T10:00:00.000Z", "type": "movie", "movie": film(1)},
                    {
                        "listed_at": "2015-06-06T21:10:21.000Z",
                        "type": "movie",
                        "movie": film(2, tmdb=2),
                    },
                    {"type": "episode", "episode": {"season": 1, "number": 1}, "show": show(7)},
                ],
            }
        )

        self.assertEqual(found["movie:1"].shelf, "watched")
        self.assertIsNone(found["movie:1"].recorded_on)
        self.assertEqual(found["movie:2"].shelf, "watchlist")
        self.assertEqual(found["movie:2"].recorded_on, datetime.date(2015, 6, 6))
        self.assertNotIn("show:7", found)

    def test_the_latest_comment_starting_a_thread_is_the_review(self):
        def comment(text, at, **fields):
            return {
                "type": "movie",
                "movie": film(1),
                "comment": {"comment": text, "created_at": at, **fields},
            }

        found = entries(
            {
                "comments-movies.json": [
                    comment(
                        "Second take.", "2024-02-01T00:00:00.000Z", spoiler=True, language="fr-CA"
                    ),
                    comment("First take.", "2024-01-01T00:00:00.000Z"),
                    comment("A reply.", "2024-03-01T00:00:00.000Z", parent_id=9),
                ]
            }
        )["movie:1"]

        self.assertEqual(found.review, "Second take.")
        self.assertEqual(found.recorded_on, datetime.date(2024, 2, 1))
        self.assertTrue(found.spoiler)
        self.assertEqual(found.language, "fr")
        self.assertEqual(found.shelf, "watched")


@override_settings(TIME_ZONE="Europe/Paris")
class SeriesTests(SimpleTestCase):
    def test_each_episode_keeps_the_day_it_was_first_seen(self):
        found = entries(
            {
                "watched-history.json": [
                    watched_episode(1, "2022-02-18T20:00:00.000Z", 1, 1),
                    watched_episode(2, "2023-05-01T20:00:00.000Z", 1, 1),
                    watched_episode(3, "2025-01-17T20:00:00.000Z", 1, 2),
                    watched_episode(4, "2025-01-24T20:00:00.000Z", 2, 1),
                ]
            }
        )

        first = found["season:7:1"]
        self.assertEqual(first.season_number, 1)
        self.assertEqual(first.episode_numbers, (1, 2))
        self.assertEqual(first.episodes_watched, 2)
        self.assertEqual(
            first.episode_days,
            ((1, datetime.date(2022, 2, 18)), (2, datetime.date(2025, 1, 17))),
        )
        self.assertEqual(first.shelf, "")
        self.assertEqual(first.ids, {"tmdb": "95396", "imdb": "tt2", "tvdb": "371980"})
        self.assertEqual(found["season:7:2"].episode_numbers, (1,))
        # A series with nothing said about it as a whole has no entry of its own.
        self.assertNotIn("show:7", found)

    def test_a_graded_episode_counts_as_seen_and_keeps_its_grade(self):
        found = entries(
            {
                "watched-history.json": [watched_episode(1, "2022-02-18T20:00:00.000Z", 1, 1)],
                "ratings-episodes.json": [
                    {
                        "rating": 9,
                        "type": "episode",
                        "episode": {"season": 1, "number": 3},
                        "show": show(7),
                    }
                ],
            }
        )["season:7:1"]

        self.assertEqual(found.episode_numbers, (1, 3))
        self.assertEqual(found.episode_days, ((1, datetime.date(2022, 2, 18)), (3, None)))
        self.assertEqual(found.episode_ratings, ((3, 4.5),))

    def test_a_graded_season_nobody_logged_an_episode_of_counts_as_seen(self):
        found = entries(
            {
                "ratings-seasons.json": [
                    {"rating": 8, "type": "season", "season": {"number": 4}, "show": show(7)}
                ]
            }
        )["season:7:4"]

        self.assertEqual(found.shelf, "watched")
        self.assertEqual(found.rating, 4.0)
        self.assertEqual(found.episode_numbers, ())

    def test_a_series_the_member_hid_from_their_progress_is_dropped(self):
        found = entries(
            {
                "watched-history.json": [watched_episode(1, "2022-02-18T20:00:00.000Z", 1, 1)],
                "hidden-progress-watched.json": [
                    {"hidden_at": "2025-03-27T13:23:17.000Z", "type": "show", "show": show(7)},
                    {"type": "show", "show": show(8, tmdb=8)},
                ],
                "ratings-shows.json": [
                    {
                        "rating": 6,
                        "rated_at": "2024-01-01T10:00:00.000Z",
                        "type": "show",
                        "show": show(7),
                    }
                ],
            }
        )

        self.assertEqual(found["show:7"].shelf, "dropped")
        self.assertEqual(found["show:7"].rating, 3.0)
        self.assertEqual(found["show:7"].recorded_on, datetime.date(2025, 3, 27))
        # Hidden without a single episode seen says nothing worth keeping.
        self.assertNotIn("show:8", found)

    def test_a_season_caught_up_on_is_dated_by_that_day_only_for_episodes_left_undated(self):
        filler = [
            watched_film(play, "2015-03-05T22:03:00.000Z", film(play, tmdb=play))
            for play in range(1, CROWDED_DAY + 2)
        ]
        caught_up = [watched_episode(500, "2015-03-05T22:03:00.000Z", 1, 1)]
        again = [watched_episode(501, "2020-05-05T20:00:00.000Z", 1, 1)]
        other = [watched_episode(502, "2015-03-05T22:03:00.000Z", 1, 2)]

        rewatched = entries({"watched-history.json": filler + caught_up + again})
        left = entries({"watched-history.json": filler + caught_up + again + other})

        self.assertIsNone(rewatched["season:7:1"].recorded_on)
        self.assertEqual(left["season:7:1"].recorded_on, datetime.date(2015, 3, 5))

    def test_a_season_is_dated_by_its_episodes_grades_or_by_its_place_on_the_watchlist(self):
        found = entries(
            {
                "ratings-episodes.json": [
                    {
                        "rating": 8,
                        "rated_at": "2021-03-23T01:43:29.000Z",
                        "type": "episode",
                        "episode": {"season": 1, "number": 2},
                        "show": show(7),
                    }
                ],
                "lists-watchlist.json": [
                    {
                        "listed_at": "2016-03-21T10:00:00.000Z",
                        "type": "season",
                        "season": {"number": 2},
                        "show": show(7),
                    }
                ],
            }
        )

        self.assertEqual(found["season:7:1"].recorded_on, datetime.date(2021, 3, 23))
        self.assertEqual(found["season:7:2"].shelf, "watchlist")
        self.assertEqual(found["season:7:2"].recorded_on, datetime.date(2016, 3, 21))

    def test_a_graded_series_nobody_logged_an_episode_of_counts_as_seen(self):
        found = entries({"ratings-shows.json": [{"rating": 10, "type": "show", "show": show(7)}]})

        self.assertEqual(found["show:7"].shelf, "watched")
        self.assertEqual(found["show:7"].rating, 5.0)

    def test_seasons_come_before_the_series_they_belong_to(self):
        refs = [
            entry.source_ref
            for entry in trakt.read(
                archive(
                    {
                        "ratings-shows.json": [{"rating": 6, "type": "show", "show": show(7)}],
                        "watched-history.json": [
                            watched_episode(1, "2022-02-18T20:00:00.000Z", 1, 1)
                        ],
                    }
                )
            )
        ]

        self.assertLess(refs.index("season:7:1"), refs.index("show:7"))


class ListTests(SimpleTestCase):
    def files(self):
        return {
            "lists-lists.json": [
                {
                    "name": "Heists",
                    "description": "Best ones.",
                    "privacy": "friends",
                    "ids": {"trakt": 5, "slug": "heists"},
                },
                {"name": "Secret", "privacy": "private", "ids": {"trakt": 6, "slug": "secret"}},
                {"name": "Shared", "privacy": "link", "ids": {"trakt": 8, "slug": "shared"}},
            ],
            "lists-list-5-heists.json": [
                {"rank": 2, "type": "movie", "movie": film(1), "notes": "The diner scene."},
                {"rank": 1, "type": "show", "show": show(7)},
                {"rank": 3, "type": "season", "season": {"number": 1}, "show": show(7)},
                {"rank": 4, "type": "person", "person": {"name": "Michael Mann"}},
            ],
        }

    def test_each_list_is_read_with_who_may_read_it_and_what_it_had_to_leave(self):
        extras = trakt.extras(archive(self.files()))
        drafts = {draft.ref: draft for draft in extras.lists}

        self.assertFalse(extras.partial)
        self.assertEqual(drafts["5"].title, "Heists")
        self.assertEqual(drafts["5"].description, "Best ones.")
        # Mutual follows on Trakt, which no audience here is as narrow as.
        self.assertEqual(drafts["5"].visibility, Visibility.PRIVATE)
        self.assertEqual(drafts["5"].skipped, 2)
        self.assertEqual(drafts["6"].visibility, Visibility.PRIVATE)
        self.assertEqual(drafts["8"].visibility, Visibility.UNLISTED)

    def test_a_title_on_a_list_carries_its_place_and_its_note(self):
        found = entries(self.files())

        self.assertEqual(found["movie:1"].lists, (("5", 2, "The diner scene."),))
        self.assertEqual(found["movie:1"].shelf, "")
        self.assertEqual(found["show:7"].lists, (("5", 1, ""),))


class NotAnExportTests(SimpleTestCase):
    def test_a_file_that_is_not_a_trakt_export_reads_as_none(self):
        self.assertIsNone(trakt.read(io.BytesIO(b"plain text")))
        self.assertEqual(trakt.extras(io.BytesIO(b"plain text")).lists, [])

    def test_a_locked_or_oversized_export_is_refused_saying_which(self):
        files = {"ratings-movies.json": [{"rating": 8, "movie": film(1)}]}
        for case, said, upload, cap in (
            ("locked", "password", locked(files), trakt_export.MAX_UNCOMPRESSED_BYTES),
            ("oversized", "too large", archive(files), 10),
        ):
            with (
                self.subTest(case),
                patch.object(trakt_export, "MAX_UNCOMPRESSED_BYTES", cap),
                self.assertRaisesMessage(Refused, said),
            ):
                trakt.read(upload)

    def test_an_export_trakt_could_not_finish_is_said_to_be_partial(self):
        extras = trakt.extras(archive({"ratings-movies.json": [], "_errors.json": []}))

        self.assertTrue(extras.partial)


class HostileFileTests(SimpleTestCase):
    """A file is somebody's upload: what it gets wrong is skipped, never a crash."""

    def test_records_of_the_wrong_shape_are_skipped(self):
        cases = {
            "film that is a list": {"watched-history.json": [{"type": "movie", "movie": [1]}]},
            "ids that are text": {
                "watched-history.json": [{"type": "movie", "id": 1, "movie": {"ids": "x"}}]
            },
            "title that is a number": {
                "watched-history.json": [
                    watched_film(1, "2024-01-02T20:00:00Z", {**film(1), "title": 5})
                ]
            },
            "id that is true": {
                "watched-history.json": [watched_film(True, "2024-01-02T20:00:00Z")]
            },
            "date past the calendar": {
                "watched-history.json": [watched_film(1, "9999-12-31T23:30:00Z")]
            },
            "date before it": {
                "watched-history.json": [watched_film(1, "0001-01-01T00:30:00+01:00")]
            },
            "date that is a number": {"watched-history.json": [watched_film(1, 20240102)]},
            "comment that is text": {
                "comments-movies.json": [{"type": "movie", "movie": film(1), "comment": "hello"}]
            },
            "comment body that is a number": {
                "comments-movies.json": [
                    {"type": "movie", "movie": film(1), "comment": {"comment": 5}}
                ]
            },
            "comment date that is a number": {
                "comments-movies.json": [
                    {
                        "type": "movie",
                        "movie": film(1),
                        "comment": {"comment": "a", "created_at": 1},
                    },
                    {
                        "type": "movie",
                        "movie": film(1),
                        "comment": {"comment": "b", "created_at": 2},
                    },
                ]
            },
            "list name, notes and privacy of the wrong kind": {
                "lists-lists.json": [
                    {"name": 5, "privacy": ["public"], "ids": {"trakt": 5, "slug": "x"}}
                ],
                "lists-list-5-x.json": [{"rank": "1", "type": ["movie"], "notes": 3}],
            },
        }
        for case, files in cases.items():
            with self.subTest(case):
                trakt.read(archive(files))
                trakt.extras(archive(files))

    def test_numbers_a_database_column_cannot_hold_are_left_out(self):
        found = entries(
            {
                "watched-history.json": [
                    watched_episode(1, "2024-01-02T20:00:00Z", -1, 1),
                    watched_episode(2, "2024-01-02T20:00:00Z", 40_000, 1),
                    watched_episode(3, "2024-01-02T20:00:00Z", 1, -4),
                    watched_episode(4, "2024-01-02T20:00:00Z", 2, 1, {**show(7), "year": -5}),
                ]
            }
        )

        self.assertEqual(list(found), ["season:7:2"])
        self.assertIsNone(found["season:7:2"].year)
