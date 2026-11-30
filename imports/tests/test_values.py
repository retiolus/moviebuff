"""Reading one value of an uploaded file: anything it gets wrong reads as nothing, never a crash."""

import datetime

from django.test import SimpleTestCase, override_settings

from imports.sources import values


class NumberTests(SimpleTestCase):
    def test_reads_a_whole_number_within_bounds_written_as_one_or_in_digits(self):
        for value, found in ((0, 0), (7, 7), ("7", 7), (" 9 ", 9), (10, 10)):
            with self.subTest(value=value):
                self.assertEqual(values.number(value, 10), found)

    def test_anything_else_reads_as_nothing(self):
        for value in (
            True,
            False,
            -1,
            11,
            "11",
            "-1",
            "²",
            "٣",
            "1e3",
            "1" * 5000,
            "1" * 21,
            7.0,
            None,
            [7],
            {"n": 7},
        ):
            with self.subTest(value=str(value)[:24]):
                self.assertIsNone(values.number(value, 10))

    def test_a_year_is_believed_only_between_the_first_films_and_two_hundred_years_on(self):
        for value, found in ((1999, 1999), ("1999", 1999), (1869, None), (2201, None), (-4, None)):
            with self.subTest(value=value):
                self.assertEqual(values.year(value), found)


class GradeTests(SimpleTestCase):
    def test_a_grade_out_of_ten_lands_on_halves_of_five(self):
        for value, found in ((10, 5.0), (7, 3.5), ("8", 4.0), (7.6, 4.0), (1, 0.5)):
            with self.subTest(value=value):
                self.assertEqual(values.out_of_ten(value), found)

    def test_no_grade_or_one_out_of_range_reads_as_nothing(self):
        for value in (0, 11, -3, True, None, "x", "1" * 5000, float("nan"), float("inf"), [8]):
            with self.subTest(value=str(value)[:24]):
                self.assertIsNone(values.out_of_ten(value))


class ShapeTests(SimpleTestCase):
    def test_an_object_or_text_of_the_wrong_kind_reads_as_empty(self):
        self.assertEqual(values.part({"ids": {"tmdb": 1}}, "ids"), {"tmdb": 1})
        for record in ({"ids": [1]}, {"ids": "x"}, [1], None):
            with self.subTest(record=record):
                self.assertEqual(values.part(record, "ids"), {})
        self.assertEqual(values.text("  Heat "), "Heat")
        self.assertEqual(values.text(5), "")
        self.assertEqual(values.ident(5), "5")
        self.assertEqual(values.ident(" 7a "), "7a")
        self.assertEqual(values.ident(True), "")
        self.assertEqual(values.rows([{"a": 1}, 2, "x", [3]]), [{"a": 1}])
        self.assertEqual(values.rows({"a": 1}), [])


@override_settings(TIME_ZONE="Europe/Paris")
class DayTests(SimpleTestCase):
    def test_a_moment_lands_on_its_day_here_and_midnight_utc_on_its_own(self):
        for value, found in (
            ("2024-01-02T23:30:00Z", datetime.date(2024, 1, 3)),
            ("2024-01-02T00:00:00.000Z", datetime.date(2024, 1, 2)),
            ("2024-01-02T20:00:00-05:00", datetime.date(2024, 1, 3)),
        ):
            with self.subTest(value=value):
                self.assertEqual(values.day(value), found)

    def test_a_utc_stamp_lands_on_its_day_here_and_a_bare_day_stays_itself(self):
        for value, found in (
            ("2024-01-02T23:30:00.0000000Z", datetime.date(2024, 1, 3)),
            ("2024-01-02T23:30:00", datetime.date(2024, 1, 3)),
            ("2024-01-02", datetime.date(2024, 1, 2)),
        ):
            with self.subTest(value=value):
                self.assertEqual(values.utc_day(value), found)

    def test_seconds_since_1970_land_on_their_day_here(self):
        for value, found in (
            (1704238200, datetime.date(2024, 1, 3)),
            ("1704238200", datetime.date(2024, 1, 3)),
            (0, None),
            (2**41, None),
            ("x", None),
        ):
            with self.subTest(value=value):
                self.assertEqual(values.epoch_day(value), found)

    def test_a_moment_past_the_calendar_or_of_the_wrong_kind_reads_as_nothing(self):
        for value in (
            "9999-12-31T23:30:00Z",
            "0001-01-01T00:30:00+01:00",
            "2024-01-02T20:00:00",
            "2024-13-02T20:00:00Z",
            20240102,
            None,
            "",
        ):
            with self.subTest(value=value):
                self.assertIsNone(values.day(value))
        for value in ("9999-12-31T23:30:00Z", "0001-01-01T00:30:00+01:00", "x", 20240102, None):
            with self.subTest(value=value):
                self.assertIsNone(values.utc_day(value))
