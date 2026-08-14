"""Reading a Letterboxd archive, and what its shape forces the reader to keep apart.

The same film is a row in three files at once, and only the file it came from
says whether its date is a viewing or a keystroke. That is the whole reason the
reader groups rather than merges, so it is pinned down here.
"""

import io
import zipfile

from django.test import SimpleTestCase

from connectors.letterboxd_export import (
    DIARY,
    RATINGS,
    REVIEWS,
    WATCHED,
    WATCHLIST,
    read_archive,
)

DIARY_CSV = (
    "Date,Name,Year,Letterboxd URI,Rating,Rewatch,Tags,Watched Date\n"
    "2023-11-01,Princess Mononoke,1997,https://boxd.it/55NUer,5,,,2010-11-01\n"
    "2024-01-05,All Your Faces,2023,https://boxd.it/5uID6F,4,Yes,\"epic, rewatch\",2024-01-04\n"
)

REVIEWS_CSV = (
    "Date,Name,Year,Letterboxd URI,Rating,Rewatch,Review,Tags,Watched Date\n"
    '2023-11-01,The Boy and the Heron,2023,https://boxd.it/55NHdl,3.5,,'
    '"A delight,\nand a puzzle.",,2023-10-29\n'
)

WATCHLIST_CSV = (
    "Date,Name,Year,Letterboxd URI\n2023-11-02,GoodFellas,1990,https://boxd.it/29FA\n"
)


def archive(**files) -> io.BytesIO:
    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w") as zf:
        for name, body in files.items():
            zf.writestr(name.replace("__", "/"), body)
    buffer.seek(0)
    return buffer


class LetterboxdArchiveTests(SimpleTestCase):
    def test_reads_each_file_under_its_own_name(self):
        export = read_archive(
            archive(**{"diary.csv": DIARY_CSV, "watchlist.csv": WATCHLIST_CSV})
        )

        self.assertEqual(len(export.of(DIARY)), 2)
        self.assertEqual(len(export.of(WATCHLIST)), 1)
        self.assertEqual(export.of(WATCHLIST)[0].name, "GoodFellas")

    def test_keeps_the_viewing_date_apart_from_the_day_it_was_typed_in(self):
        row = read_archive(archive(**{"diary.csv": DIARY_CSV})).of(DIARY)[0]

        self.assertEqual(row.date, "2023-11-01")
        self.assertEqual(row.watched_date, "2010-11-01")

    def test_reads_a_rewatch_and_its_tags(self):
        row = read_archive(archive(**{"diary.csv": DIARY_CSV})).of(DIARY)[1]

        self.assertTrue(row.rewatch)
        self.assertEqual(row.tags, ("epic", "rewatch"))

    def test_reads_a_review_across_several_lines(self):
        row = read_archive(archive(**{"reviews.csv": REVIEWS_CSV})).of(REVIEWS)[0]

        self.assertEqual(row.review, "A delight,\nand a puzzle.")
        self.assertEqual(row.rating, "3.5")

    def test_a_file_the_archive_does_not_hold_is_not_an_error(self):
        export = read_archive(archive(**{"diary.csv": DIARY_CSV}))

        self.assertEqual(export.of(RATINGS), [])
        self.assertEqual(export.of(WATCHED), [])

    def test_what_the_member_deleted_stays_deleted(self):
        export = read_archive(
            archive(**{"diary.csv": DIARY_CSV, "deleted__diary.csv": WATCHLIST_CSV})
        )

        self.assertEqual([row.name for row in export.of(DIARY)][:1], ["Princess Mononoke"])
        self.assertEqual(len(export.of(DIARY)), 2)

    def test_a_row_naming_no_film_is_dropped(self):
        export = read_archive(
            archive(**{"watchlist.csv": "Date,Name,Year,Letterboxd URI\n2023-11-02,,,\n"})
        )

        # An export whose every row is unusable is still an export, and reads as
        # empty. Only something that is not one at all comes back as ``None``.
        self.assertEqual(export.of(WATCHLIST), [])
        self.assertFalse(export)

    def test_a_year_that_is_not_one_reads_as_unknown(self):
        export = read_archive(
            archive(**{"watchlist.csv": "Date,Name,Year,Letterboxd URI\n2023,Blue,,x\n"})
        )

        self.assertIsNone(export.of(WATCHLIST)[0].year)

    def test_something_that_is_not_an_archive_is_refused(self):
        self.assertIsNone(read_archive(io.BytesIO(b"Date,Name\n2023,Blue\n")))

    def test_an_archive_holding_none_of_the_files_is_refused(self):
        self.assertIsNone(read_archive(archive(**{"comments.csv": "Date,Content\n"})))
