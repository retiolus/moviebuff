from django.test import SimpleTestCase

from moviebuff.calendar_ical import escape, fold


class ICalendarTextTests(SimpleTestCase):
    def test_the_characters_with_a_meaning_are_escaped(self):
        self.assertEqual(escape("a\\b;c,d\ne"), "a\\\\b\\;c\\,d\\ne")

    def test_control_characters_are_dropped_but_the_tab(self):
        self.assertEqual(escape("a\x0bb\x1fc\x7fd\te"), "abcd\te")

    def test_a_long_line_is_folded_without_splitting_a_character(self):
        line = "SUMMARY:" + "é" * 100

        pieces = fold(line).split("\r\n")

        self.assertGreater(len(pieces), 1)
        self.assertTrue(all(len(piece.encode()) <= 75 for piece in pieces))
        self.assertTrue(all(piece.startswith(" ") for piece in pieces[1:]))
        self.assertEqual("".join(piece.removeprefix(" ") for piece in pieces), line)

    def test_a_short_line_is_left_alone(self):
        self.assertEqual(fold("VERSION:2.0"), "VERSION:2.0")
