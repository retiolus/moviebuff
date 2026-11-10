"""How long a film runs, written the way the reader's language writes it."""

from django.template import Context, Template
from django.test import SimpleTestCase
from django.utils import translation

TEMPLATE = Template("{% load movie_tags %}{% runtime minutes %}")


def rendered(minutes, language="en"):
    with translation.override(language):
        return TEMPLATE.render(Context({"minutes": minutes})).strip()


class RuntimeTests(SimpleTestCase):
    def test_a_length_is_read_as_hours_and_minutes(self):
        self.assertEqual(rendered(166), "2h 46m")

    def test_a_round_number_of_hours_does_not_end_on_a_zero(self):
        self.assertEqual(rendered(120), "2h")

    def test_a_short_film_is_only_minutes(self):
        self.assertEqual(rendered(42), "42m")

    def test_a_length_nobody_knows_is_written_as_nothing(self):
        self.assertEqual(rendered(None), "")
        self.assertEqual(rendered(""), "")
        self.assertEqual(rendered(0), "")

    def test_a_catalogue_puts_the_marks_where_its_language_puts_them(self):
        # The splitting is arithmetic and the spelling is not: this is the whole
        # reason the two numbers reach a template rather than being joined up in
        # Python and handed over as a finished string.
        self.assertEqual(rendered(166, language="fr"), "2 h 46")
