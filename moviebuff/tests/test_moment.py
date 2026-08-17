"""When something happened, in the length a feed has room for."""

from datetime import timedelta

from django.template import Context, Template
from django.test import SimpleTestCase
from django.utils import timezone, translation

from moviebuff.templatetags.moment import short_form


def drawn(at, extra=""):
    """Render the tag the way a template does."""
    return Template("{% load moment %}{% moment at " + extra + " %}").render(
        Context({"at": at})
    )


class ShortFormTests(SimpleTestCase):
    def setUp(self):
        self.now = timezone.now()

    def said(self, **gap):
        return short_form(self.now - timedelta(**gap), self.now)

    def test_the_last_minute_is_not_counted(self):
        # "0m" is a number that says nothing a word does not say better.
        self.assertEqual(self.said(seconds=5), "now")

    def test_an_age_is_named_in_one_unit(self):
        self.assertEqual(self.said(minutes=13), "13m")
        self.assertEqual(self.said(hours=3), "3h")
        self.assertEqual(self.said(days=3), "3d")

    def test_the_unit_is_the_largest_that_fits(self):
        # Not "90m", which is a division the reader would have to do.
        self.assertEqual(self.said(minutes=90), "1h")
        self.assertEqual(self.said(hours=26), "1d")

    def test_a_week_is_where_an_age_becomes_a_date(self):
        self.assertEqual(self.said(days=6, hours=23), "6d")
        self.assertNotIn("d", self.said(days=8))

    def test_a_date_from_this_year_does_not_carry_it(self):
        # The one year a reader never has to be told.
        said = short_form(self.now - timedelta(days=30), self.now)
        self.assertNotIn(str(timezone.localtime(self.now).year), said)

    def test_a_date_from_another_year_carries_it(self):
        then = self.now - timedelta(days=400)
        self.assertIn(str(timezone.localtime(then).year), short_form(then, self.now))

    def test_a_clock_ahead_of_ours_does_not_count_backwards(self):
        # A peer's server can be a minute fast, and "-1m" reads as a bug.
        self.assertEqual(short_form(self.now + timedelta(hours=2), self.now), "now")


class FrenchTests(SimpleTestCase):
    def test_the_units_are_the_reader_s_own(self):
        now = timezone.now()
        with translation.override("fr"):
            said = short_form(now - timedelta(minutes=13), now)
        self.assertIn("13", said)
        self.assertIn("min", said)


class TagTests(SimpleTestCase):
    def setUp(self):
        self.at = timezone.now() - timedelta(hours=3)

    def test_the_instant_is_carried_for_the_browser_to_redraw(self):
        html = drawn(self.at)
        # Offset and all: it is the one thing on the element both ends agree on.
        self.assertIn(f'datetime="{timezone.localtime(self.at).isoformat()}"', html)
        self.assertIn("data-local-time", html)

    def test_the_short_form_is_what_is_read(self):
        self.assertIn(">3h<", drawn(self.at))

    def test_the_whole_moment_is_a_hover_away(self):
        # Nothing is lost by shortening it; it only stops being in the way.
        html = drawn(self.at)
        self.assertIn("title=", html)
        self.assertIn(str(timezone.localtime(self.at).year), html)

    def test_the_full_form_says_it_all_and_offers_no_hover(self):
        html = drawn(self.at, "full=True")
        self.assertIn('data-local-time="full"', html)
        self.assertNotIn("title=", html)
        self.assertIn(str(timezone.localtime(self.at).year), html)

    def test_a_class_asked_for_is_carried(self):
        self.assertIn('class="activity-when"', drawn(self.at, '"activity-when"'))

    def test_nothing_at_all_when_there_is_no_moment(self):
        # Cards are built from what a peer sent, and a peer can send no date.
        self.assertEqual(drawn(None).strip(), "")


class UnitsForTheBrowserTests(SimpleTestCase):
    """The script redraws these ages and cannot guess the reader's language."""

    def test_the_units_are_handed_over_once(self):
        html = Template("{% load moment %}{% moment_units %}").render(Context({}))
        self.assertIn('id="moment-units"', html)
        self.assertIn("%(count)sm", html)

    def test_they_are_handed_over_in_the_reader_s_language(self):
        with translation.override("fr"):
            html = Template("{% load moment %}{% moment_units %}").render(Context({}))
        self.assertIn("min", html)
