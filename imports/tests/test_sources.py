"""Reading each export into the one shape: which row about a film is believed, and what a score
was worth.
"""

import datetime
import gzip
import io
import zipfile
from unittest.mock import patch

from django.test import SimpleTestCase

from connectors import letterboxd_export, myanimelist_export
from imports.sources import (
    DROPPED,
    MOVIE,
    SOURCE_CHOICES,
    TV,
    WATCHED,
    WATCHLIST,
    Refused,
    source,
    sources,
)
from lists.models import Visibility


def letterboxd_archive(**files) -> io.BytesIO:
    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w") as zf:
        for name, body in files.items():
            zf.writestr(name, body)
    buffer.seek(0)
    return buffer


def tampered(archive: io.BytesIO, *, flags: int = 0, method: int | None = None) -> io.BytesIO:
    """Return the zip with its first file said to be encrypted, or compressed by ``method``."""
    raw = bytearray(archive.getvalue())
    for signature, at in ((b"PK\x03\x04", 6), (b"PK\x01\x02", 8)):
        start = raw.index(signature) + at
        raw[start] |= flags
        if method is not None:
            raw[start + 2 : start + 4] = method.to_bytes(2, "little")
    return io.BytesIO(bytes(raw))


def mal_document(*animes) -> io.BytesIO:
    body = f"<myanimelist>{''.join(animes)}</myanimelist>"
    return io.BytesIO(gzip.compress(body.encode()))


def anime(mal_id, **fields) -> str:
    fields.setdefault("series_title", f"Anime {mal_id}")
    fields.setdefault("series_type", "TV")
    cells = "".join(f"<{tag}>{value}</{tag}>" for tag, value in fields.items())
    return f"<anime><series_animedb_id>{mal_id}</series_animedb_id>{cells}</anime>"


class RegistryTests(SimpleTestCase):
    def test_every_offered_source_can_be_built(self):
        self.assertEqual([found.key for found in sources()], [key for key, _ in SOURCE_CHOICES])

    def test_a_source_nobody_offers_is_not_built(self):
        self.assertIsNone(source("simkl"))


WATCHED_HEAT = {"watched.csv": "Date,Name,Year,Letterboxd URI\n2023-11-01,Heat,1995,a\n"}


class LetterboxdSourceTests(SimpleTestCase):
    def test_one_film_named_by_three_files_becomes_one_entry(self):
        entries = source("letterboxd").entries(
            letterboxd_archive(
                **{
                    "watched.csv": ("Date,Name,Year,Letterboxd URI\n2023-11-01,Parasite,2019,x\n"),
                    "ratings.csv": (
                        "Date,Name,Year,Letterboxd URI,Rating\n2023-11-01,Parasite,2019,x,4\n"
                    ),
                    "diary.csv": (
                        "Date,Name,Year,Letterboxd URI,Rating,Rewatch,Tags,Watched Date\n"
                        "2023-11-02,Parasite,2019,x,4,,,2019-12-01\n"
                    ),
                }
            )
        )

        self.assertEqual(len(entries), 1)
        self.assertEqual(entries[0].title, "Parasite")
        self.assertEqual(entries[0].kind, MOVIE)
        self.assertEqual(entries[0].rating, 4.0)

    def test_the_diary_dates_the_viewing_the_ratings_file_only_timestamps(self):
        entries = source("letterboxd").entries(
            letterboxd_archive(
                **{
                    "ratings.csv": (
                        "Date,Name,Year,Letterboxd URI,Rating\n2023-11-01,Parasite,2019,x,4\n"
                    ),
                    "diary.csv": (
                        "Date,Name,Year,Letterboxd URI,Rating,Rewatch,Tags,Watched Date\n"
                        "2023-11-02,Parasite,2019,x,4,,,2019-12-01\n"
                    ),
                }
            )
        )

        self.assertEqual(entries[0].watched_date.isoformat(), "2019-12-01")

    def test_a_film_only_ticked_is_not_dated_by_the_day_it_was_ticked(self):
        entries = source("letterboxd").entries(
            letterboxd_archive(
                **{"watched.csv": "Date,Name,Year,Letterboxd URI\n2023-11-01,Heat,1995,x\n"}
            )
        )

        self.assertIsNone(entries[0].watched_date)
        # Kept apart, for ordering the record among the member's others.
        self.assertEqual(entries[0].recorded_on.isoformat(), "2023-11-01")

    def test_a_film_is_recorded_on_the_day_it_was_marked_seen_rated_or_added(self):
        watched = "Date,Name,Year,Letterboxd URI\n2021-01-01,Heat,1995,x\n"
        rated = "Date,Name,Year,Letterboxd URI,Rating\n2022-02-02,Heat,1995,x,4\n"
        wanted = "Date,Name,Year,Letterboxd URI\n2023-03-03,Heat,1995,x\n"
        diary = (
            "Date,Name,Year,Letterboxd URI,Rating,Rewatch,Tags,Watched Date\n"
            "2024-04-04,Heat,1995,x,4,,,2011-02-02\n"
        )
        for label, files, day in (
            ("seen", {"diary.csv": diary, "ratings.csv": rated, "watched.csv": watched}, 2021),
            ("rated", {"diary.csv": diary, "ratings.csv": rated}, 2022),
            ("on the watchlist", {"watchlist.csv": wanted}, 2023),
            ("logged", {"diary.csv": diary}, 2024),
        ):
            with self.subTest(label):
                entries = source("letterboxd").entries(letterboxd_archive(**files))

                self.assertEqual(entries[0].recorded_on.year, day)

    def test_each_day_in_the_diary_is_a_viewing_and_its_review_is_the_same_one(self):
        entries = source("letterboxd").entries(
            letterboxd_archive(
                **{
                    "diary.csv": (
                        "Date,Name,Year,Letterboxd URI,Rating,Rewatch,Tags,Watched Date\n"
                        "2019-12-02,Parasite,2019,x,3,,,2019-12-01\n"
                        "2026-03-15,Parasite,2019,y,4.5,Yes,,2026-03-14\n"
                        "2026-03-15,Parasite,2019,z,4,Yes,,2026-03-14\n"
                    ),
                    "reviews.csv": (
                        "Date,Name,Year,Letterboxd URI,Rating,Rewatch,Review,Tags,Watched Date\n"
                        "2019-12-02,Parasite,2019,x,3,,Sharp.,,2019-12-01\n"
                        "2026-03-15,Parasite,2019,y,4.5,Yes,Sharper.,,2026-03-14\n"
                    ),
                    "ratings.csv": (
                        "Date,Name,Year,Letterboxd URI,Rating\n2026-03-15,Parasite,2019,f,2\n"
                    ),
                }
            )
        )

        (entry,) = entries
        self.assertEqual(
            entry.viewings,
            (
                ("parasite::2019::2019-12-01", datetime.date(2019, 12, 1)),
                ("parasite::2019::2026-03-14", datetime.date(2026, 3, 14)),
            ),
        )
        self.assertEqual(entry.source_ref, "parasite::2019")
        self.assertEqual(entry.watched_date, datetime.date(2019, 12, 1))
        # One grade per title: the most recent viewing's.
        self.assertEqual((entry.rating, entry.review), (4.5, "Sharper."))

    def test_a_lone_rewatch_is_one_viewing(self):
        diary = (
            "Date,Name,Year,Letterboxd URI,Rating,Rewatch,Tags,Watched Date\n"
            "2026-03-15,Heat,1995,x,,Yes,,2026-03-14\n"
        )
        entries = source("letterboxd").entries(letterboxd_archive(**{"diary.csv": diary}))

        self.assertEqual(
            entries[0].viewings, (("heat::1995::2026-03-14", datetime.date(2026, 3, 14)),)
        )

    def test_a_grade_no_viewing_carries_comes_from_the_ratings_file(self):
        entries = source("letterboxd").entries(
            letterboxd_archive(
                **{
                    "ratings.csv": (
                        "Date,Name,Year,Letterboxd URI,Rating\n2023-11-01,Parasite,2019,f,2\n"
                    ),
                    "reviews.csv": (
                        "Date,Name,Year,Letterboxd URI,Rating,Rewatch,Review,Tags,Watched Date\n"
                        "2023-11-02,Parasite,2019,x,,,Sharp.,,\n"
                    ),
                }
            )
        )

        self.assertEqual((entries[0].rating, entries[0].review), (2.0, "Sharp."))
        self.assertEqual((entries[0].viewings, entries[0].watched_date), ((), None))

    def test_a_review_written_in_html_reads_as_plain_text(self):
        cases = {
            "<i>Fjord</i> &amp; <b>Mungiu</b>": "Fjord & Mungiu",
            "One.\r\n\r\nTwo.<br />Three.": "One.\n\nTwo.\nThree.",
            '<a href="https://example.org/full/">the full review</a>.': (
                "the full review (https://example.org/full/)."
            ),
            '<a href="https://letterboxd.com/film/give-me-pity/">vibrant</a>': "vibrant",
            '<a href="https://boxd.it/abc">see</a>': "see",
            '<a href="https://example.org/">https://example.org/</a>': "https://example.org/",
            '<a href="javascript:alert(1)">click</a>': "click",
            "<blockquote>Quoted.</blockquote> Mine.": "Quoted.\n\nMine.",
            "<p>One</p><p>Two</p>": "One\n\nTwo",
            '<a href="//example.org/x">see</a>': "see (https://example.org/x)",
            "Loved it <3 and 2 < 3": "Loved it <3 and 2 < 3",
            "Read x <b and y, <insert joke here>": "Read x <b and y, <insert joke here>",
            "AT&T &not this &lt;3": "AT&T &not this <3",
        }
        for written, read in cases.items():
            with self.subTest(written=written):
                body = (
                    "Date,Name,Year,Letterboxd URI,Rating,Rewatch,Review,Tags,Watched Date\n"
                    f'2023-11-02,Parasite,2019,x,4,,"{written.replace(chr(34), chr(34) * 2)}",,\n'
                )
                entries = source("letterboxd").entries(letterboxd_archive(**{"reviews.csv": body}))
                self.assertEqual(entries[0].review, read)

    def test_a_film_only_on_the_watchlist_is_one_to_watch(self):
        entries = source("letterboxd").entries(
            letterboxd_archive(
                **{
                    "watchlist.csv": (
                        "Date,Name,Year,Letterboxd URI\n2023-11-02,GoodFellas,1990,x\n"
                    )
                }
            )
        )

        self.assertEqual(entries[0].shelf, WATCHLIST)

    def test_being_on_the_watchlist_too_does_not_unwatch_a_film(self):
        entries = source("letterboxd").entries(
            letterboxd_archive(
                **{
                    "watched.csv": "Date,Name,Year,Letterboxd URI\n2023-11-01,Heat,1995,x\n",
                    "watchlist.csv": "Date,Name,Year,Letterboxd URI\n2023-11-02,Heat,1995,x\n",
                }
            )
        )

        self.assertEqual(len(entries), 1)
        self.assertEqual(entries[0].shelf, WATCHED)

    def test_the_film_s_page_is_linked_before_the_member_s_log_of_it(self):
        diary = (
            "Date,Name,Year,Letterboxd URI,Rating,Rewatch,Tags,Watched Date\n"
            "2023-11-02,Heat,1995,https://boxd.it/log,,,,2011-02-02\n"
        )
        watched = "Date,Name,Year,Letterboxd URI\n2023-11-01,Heat,1995,https://boxd.it/film\n"
        for label, files, link in (
            ("both", {"diary.csv": diary, "watched.csv": watched}, "https://boxd.it/film"),
            ("diary alone", {"diary.csv": diary}, "https://boxd.it/log"),
        ):
            with self.subTest(label):
                entries = source("letterboxd").entries(letterboxd_archive(**files))

                self.assertEqual(entries[0].link, link)

    def test_only_an_https_page_on_letterboxd_is_linked(self):
        for uri, kept in (
            ("https://letterboxd.com/film/heat-1995/", True),
            ("https://boxd.it/2a1i", True),
            ("http://boxd.it/2a1i", False),
            ("https://example.com/film/heat-1995/", False),
            ("https://letterboxd.com.example.com/", False),
            ("https://letterboxd.com@example.com/", False),
            ("https://letterboxd.com:8443/film/heat-1995/", False),
            ("https://boxd.it/2a 1i", False),
            ("https://example.com\\.boxd.it/login", False),
            ("https://boxd.it:/2a1i", False),
            ("https://@boxd.it/2a1i", False),
            ("javascript:alert(1)//boxd.it", False),
        ):
            with self.subTest(uri):
                watched = f"Date,Name,Year,Letterboxd URI\n2023-11-01,Heat,1995,{uri}\n"
                entries = source("letterboxd").entries(
                    letterboxd_archive(**{"watched.csv": watched})
                )

                self.assertEqual(entries[0].link, uri if kept else "")

    def test_the_same_export_twice_names_its_rows_the_same_way(self):
        diary = "Date,Name,Year,Letterboxd URI,Rating,Rewatch,Tags,Watched Date\n{},,,,2011-02-02\n"
        archive = {"watched.csv": "Date,Name,Year,Letterboxd URI\n2023-11-01,Heat,1995,a\n"}
        again = {"diary.csv": diary.format("2024-02-02,Heat,1995,b")}
        third = {"diary.csv": diary.format("2025-01-01,Heat,1995,c")}

        first, second, last = (
            source("letterboxd").entries(letterboxd_archive(**files))[0]
            for files in (archive, again, third)
        )

        # The address differs between two exports of one account; the re-import reference must
        # not.
        self.assertEqual(first.source_ref, second.source_ref)
        self.assertEqual(second.viewings, last.viewings)

    def test_a_file_that_is_not_an_export_reads_as_nothing(self):
        self.assertIsNone(source("letterboxd").entries(io.BytesIO(b"Name,Year\nHeat,1995")))

    def test_an_archive_compressed_in_a_way_nothing_reads_reads_as_nothing(self):
        archive = tampered(letterboxd_archive(**WATCHED_HEAT), method=99)

        self.assertIsNone(source("letterboxd").entries(archive))

    def test_a_locked_or_oversized_archive_is_refused_saying_which(self):
        for case, said, archive, cap in (
            ("locked", "password", tampered(letterboxd_archive(**WATCHED_HEAT), flags=0x01), None),
            ("oversized", "too large", letterboxd_archive(**WATCHED_HEAT), 10),
        ):
            with (
                self.subTest(case),
                patch.object(
                    letterboxd_export,
                    "MAX_UNCOMPRESSED_BYTES",
                    cap or letterboxd_export.MAX_UNCOMPRESSED_BYTES,
                ),
            ):
                for read in (source("letterboxd").entries, source("letterboxd").extras):
                    archive.seek(0)
                    with self.assertRaisesMessage(Refused, said):
                        read(archive)


# ``lists/<name>.csv``: a title line, the list's row, a blank line, the films; the description
# spans lines inside its quotes, a blank one included.
HEISTS = (
    "Letterboxd list export v7\n"
    "Date,Name,Tags,URL,Description\n"
    '2024-08-01,Heists ,"crime, ranked",https://boxd.it/AbCd,"The <i>best</i> ones.\n'
    "\n"
    '[This list is in progress &amp; ranked.]"\n'
    "\n"
    "Position,Name,Year,URL,Description\n"
    "1,Thief,1981,https://boxd.it/1aB,\n"
    "2,Heat,1995,https://boxd.it/2cD,<i>The</i> diner scene.\n"
)


class LetterboxdListTests(SimpleTestCase):
    def archive(self, **files):
        files.setdefault("watched.csv", "Date,Name,Year,Letterboxd URI\n2023-11-01,Heat,1995,x\n")
        return letterboxd_archive(**files)

    def test_a_list_places_its_films_in_its_order_with_their_notes(self):
        entries = source("letterboxd").entries(self.archive(**{"lists/heists.csv": HEISTS}))

        by_title = {entry.title: entry for entry in entries}
        self.assertEqual(by_title["Heat"].lists, (("https://boxd.it/AbCd", 2, "The diner scene."),))
        self.assertEqual(by_title["Thief"].lists, (("https://boxd.it/AbCd", 1, ""),))

    def test_a_film_only_on_a_list_says_nothing_of_having_seen_it(self):
        entries = source("letterboxd").entries(self.archive(**{"lists/heists.csv": HEISTS}))

        thief = next(entry for entry in entries if entry.title == "Thief")
        self.assertEqual((thief.shelf, thief.rating, thief.year), ("", None, 1981))
        self.assertEqual(thief.link, "https://boxd.it/1aB")
        self.assertEqual(next(e for e in entries if e.title == "Heat").shelf, WATCHED)

    def test_the_list_comes_as_text_kept_to_its_owner(self):
        drafts = source("letterboxd").extras(self.archive(**{"lists/heists.csv": HEISTS})).lists

        self.assertEqual(len(drafts), 1)
        self.assertEqual(drafts[0].ref, "https://boxd.it/AbCd")
        self.assertEqual(drafts[0].title, "Heists")
        self.assertEqual(
            drafts[0].description, "The best ones.\n\n[This list is in progress & ranked.]"
        )
        # The export does not say who could read it on Letterboxd.
        self.assertEqual(drafts[0].visibility, Visibility.PRIVATE)

    def test_a_deleted_or_empty_list_is_not_offered(self):
        empty = HEISTS.split("Position")[0] + "Position,Name,Year,URL,Description\n"

        export = self.archive(**{"deleted/lists/heists.csv": HEISTS, "lists/empty.csv": empty})

        self.assertEqual(source("letterboxd").extras(export).lists, [])
        export.seek(0)
        self.assertTrue(all(not entry.lists for entry in source("letterboxd").entries(export)))


class MyAnimeListSourceTests(SimpleTestCase):
    def test_a_score_out_of_ten_becomes_one_out_of_five(self):
        entries = source("mal").entries(mal_document(anime(1, my_score=9), anime(2, my_score=0)))

        self.assertEqual(entries[0].rating, 4.5)
        self.assertIsNone(entries[1].rating)

    def test_carries_the_number_the_matcher_looks_the_title_up_by(self):
        entries = source("mal").entries(mal_document(anime(41457)))

        self.assertEqual(entries[0].ids, {"mal": "41457"})
        self.assertEqual(entries[0].source_ref, "41457")
        self.assertEqual(entries[0].link, "https://myanimelist.net/anime/41457")

    def test_tells_a_film_from_a_series_and_counts_only_a_series_episodes(self):
        entries = source("mal").entries(
            mal_document(
                anime(1, series_type="Movie", my_watched_episodes=1, series_episodes=1),
                anime(2, series_type="TV", my_watched_episodes=11, series_episodes=12),
            )
        )

        film, series = entries
        self.assertEqual(film.kind, MOVIE)
        self.assertEqual(film.episodes_watched, 0)
        self.assertEqual(series.kind, TV)
        self.assertEqual((series.episodes_watched, series.episodes_total), (11, 12))

    def test_reads_the_standing_and_what_the_member_wrote(self):
        entries = source("mal").entries(
            mal_document(
                anime(1, my_status="Dropped", my_comments="Lost me at four."),
                anime(2, my_status="Completed", my_finish_date="2025-06-03"),
            )
        )

        self.assertEqual(entries[0].shelf, DROPPED)
        self.assertEqual(entries[0].review, "Lost me at four.")
        self.assertIsNone(entries[0].watched_date)
        self.assertEqual(entries[1].shelf, WATCHED)
        self.assertEqual(entries[1].watched_date.isoformat(), "2025-06-03")

    def test_a_file_that_is_not_an_export_reads_as_nothing(self):
        self.assertIsNone(source("mal").entries(io.BytesIO(b"<html></html>")))

    def test_a_damaged_gzip_reads_as_nothing(self):
        whole = mal_document(anime(1)).getvalue()
        for case, body in (
            ("cut short", whole[:-12]),
            ("not deflate", whole[:10] + b"\xff" * 40),
        ):
            with self.subTest(case):
                self.assertIsNone(source("mal").entries(io.BytesIO(body)))

    def test_a_gzip_unpacking_past_the_cap_is_refused(self):
        body = mal_document(anime(1, my_comments="a" * 4000))

        with patch.object(myanimelist_export, "MAX_BYTES", 2000):
            self.assertIsNone(source("mal").entries(body))
