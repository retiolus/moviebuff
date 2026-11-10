"""What the calendar covers, what shape it takes, and where its dates come from."""

import calendar
import datetime

from django.contrib.auth.models import User
from django.test import TestCase
from django.urls import reverse
from django.utils import timezone

from movies.models import Movie, Watchlist
from tv.models import TvProgress, TvShow
from users.models import UserProfile


def _a_month_starting_mid_week():
    """The first of a month from this one on that starts on neither of the days a
    week opens on here (Sunday in English, Monday in French), so its grid always
    draws days of the month before. Near today: the page refuses a month years off.
    """
    month = timezone.localdate().replace(day=1)
    while month.weekday() in (calendar.SUNDAY, calendar.MONDAY):
        month = (month + datetime.timedelta(days=32)).replace(day=1)
    return month


class CalendarControlsTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        cls.user = User.objects.create_user(username="alice", password="pw")
        cls.soon = timezone.localdate() + datetime.timedelta(days=3)

    def setUp(self):
        self.client.force_login(self.user)

    def _page(self, **asked):
        return self.client.get(reverse("actor", args=["alice"]), {"tab": "calendar", **asked})

    def test_it_opens_naming_no_shape_and_draws_both(self):
        # The server is never told how wide the screen is, so both shapes go out
        # and the stylesheet keeps the one that fits.
        response = self._page()

        self.assertEqual(response.context["calendar"]["view"], "auto")
        self.assertContains(response, "cal-auto")
        self.assertContains(response, "cal-shape-month")
        self.assertContains(response, "cal-shape-agenda")

    def test_the_agenda_asked_for_is_the_only_shape_sent(self):
        response = self._page(view="agenda")

        self.assertEqual(response.context["calendar"]["view"], "agenda")
        self.assertContains(response, "cal-shape-agenda")
        self.assertNotContains(response, "cal-shape-month")
        # Nothing to pick between, so nothing for the width to pick with.
        self.assertNotContains(response, "cal-auto")

    def test_the_month_asked_for_is_still_the_agenda_on_a_phone(self):
        """A phone reads the calendar as the agenda: asking for the month is
        asking for what a desk shows anyway, and the width still decides."""
        response = self._page(view="month")

        self.assertEqual(response.context["calendar"]["view"], "auto")
        self.assertContains(response, "cal-auto")
        self.assertContains(response, "cal-shape-agenda")

    def test_a_phone_is_not_offered_a_shape_to_switch_to(self):
        self.assertContains(self._page(), "cal-shape-toggle")

    def test_a_view_nobody_minted_leaves_the_width_to_decide(self):
        self.assertEqual(self._page(view="spiral").context["calendar"]["view"], "auto")

    def test_widening_the_scopes_keeps_the_shape_that_was_asked_for(self):
        # And keeps "no shape asked for" too, or applying a filter on a phone
        # would quietly pin the calendar to whichever shape the form named.
        self.assertNotContains(self._page(), 'name="view"')
        self.assertContains(self._page(view="agenda"), 'name="view" value="agenda"')

    def test_the_month_draws_a_grid_of_whole_weeks(self):
        grid = self._page().context["calendar"]["grid"]

        self.assertEqual(len(grid["heads"]), 7)
        self.assertTrue(all(len(week) == 7 for week in grid["weeks"]))

    def test_the_toggle_carries_the_scopes_across(self):
        response = self._page(scope="watched")

        self.assertContains(response, "view=agenda&amp;scope=watched")

    def test_walking_the_months_leaves_the_width_to_decide(self):
        response = self._page()
        following = response.context["calendar"]["next_month"].strftime("%Y-%m")

        self.assertContains(response, f'href="?tab=calendar&amp;month={following}"')

    def test_the_agenda_is_not_stretched_by_the_month_beside_it(self):
        # Both shapes share one fetch, and the grid can be walked back to a
        # month the agenda would never reach — it only ever opens a week in the
        # past. The list must not quietly grow to the grid's window.
        long_ago = timezone.localdate().replace(day=1) - datetime.timedelta(days=120)
        movie = Movie.objects.create(
            tmdb_id=42, title="Back Then", overview="", release_date=long_ago
        )
        Watchlist.objects.create(user=self.user, movie=movie)

        # The whole watchlist, or a film that already opened is dropped before
        # either shape sees it and there is nothing to tell apart.
        how = self._page(month=long_ago.strftime("%Y-%m"), scope="watchlist").context["calendar"]

        self.assertEqual(how["view"], "auto")
        self.assertEqual(how["holds_month"], 1)
        self.assertEqual(how["holds_agenda"], 0)

    def test_a_scope_nobody_offers_is_dropped(self):
        self.assertEqual(self._page(scope=["dropped"]).context["calendar"]["scopes"], ())

    def test_a_month_nobody_minted_falls_back_to_this_one(self):
        how = self._page(view="month", month="banana").context["calendar"]

        self.assertEqual(how["month"], timezone.localdate().replace(day=1))
        self.assertTrue(how["on_this_month"])

    def test_the_page_says_which_country_its_dates_are_for(self):
        UserProfile.objects.filter(user=self.user).update(country="BE")

        response = self._page()

        self.assertContains(response, "Belgium")
        self.assertContains(response, "🇧🇪")

    def test_the_scopes_are_a_plain_form_that_works_without_a_script(self):
        # The button is what scripting hides, never what it adds.
        response = self._page()

        self.assertContains(response, 'name="scope"')
        self.assertContains(response, "shelf-controls-apply")

    def test_an_empty_month_says_so_in_its_own_words(self):
        self.assertContains(self._page(view="month"), "Nothing this month")

    def test_the_month_only_covers_the_weeks_it_draws(self):
        # The agenda rolls forward a year; the grid stops at its own edges, and
        # the two must not be made to share a window.
        movie = Movie.objects.create(
            tmdb_id=1,
            title="Later",
            overview="",
            release_date=timezone.localdate() + datetime.timedelta(days=120),
        )
        Watchlist.objects.create(user=self.user, movie=movie)

        how = self._page().context["calendar"]
        self.assertEqual(how["holds_agenda"], 1)
        self.assertEqual(how["holds_month"], 0)

    def test_a_crowded_day_says_how_many_more_it_holds(self):
        for number in range(6):
            movie = Movie.objects.create(
                tmdb_id=number + 1, title=f"Film {number}", overview="", release_date=self.soon
            )
            Watchlist.objects.create(user=self.user, movie=movie)

        self.assertContains(self._page(view="month", month=self.soon.strftime("%Y-%m")), "more")


class SaidInMoreThanColourTests(TestCase):
    """Nothing on this page may be carried by an ink and nothing else."""

    @classmethod
    def setUpTestData(cls):
        cls.user = User.objects.create_user(username="alice", password="pw")
        cls.soon = timezone.localdate() + datetime.timedelta(days=3)
        movie = Movie.objects.create(
            tmdb_id=1, title="Dune: Part Three", overview="", release_date=cls.soon
        )
        Watchlist.objects.create(user=cls.user, movie=movie)

    def setUp(self):
        self.client.force_login(self.user)

    def _page(self, **asked):
        return self.client.get(reverse("actor", args=["alice"]), {"tab": "calendar", **asked})

    def test_a_pill_says_which_shelf_it_is_on_where_a_pointer_can_read_it(self):
        # The agenda has a badge for this; a grid cell has no room for one, and
        # a pill that said it only in ink would say nothing to a reader who
        # cannot tell the three inks apart.
        response = self._page(view="month", month=self.soon.strftime("%Y-%m"))

        self.assertContains(response, "Dune: Part Three · In cinemas · Watchlist")

    def test_a_day_of_the_month_either_side_names_its_month(self):
        # Otherwise the only thing separating the 30th of August from the 30th
        # of September is a tint, and on a phone the cell is too small to spare
        # anything else. A month that fills its weeks exactly has no such day,
        # so the test reads one that starts mid-week whatever the language.
        response = self._page(view="month", month=_a_month_starting_mid_week().strftime("%Y-%m"))
        grid = response.context["calendar"]["grid"]
        outside = [day for week in grid["weeks"] for day in week if not day["in_month"]]

        self.assertTrue(outside)
        self.assertContains(response, outside[0]["day"].strftime("%b"))

    def test_the_agenda_marks_today(self):
        # It opens a week in the past, so a reader scrolling it needs somewhere
        # to come back to.
        Movie.objects.filter(tmdb_id=1).update(release_date=timezone.localdate())

        response = self._page()

        self.assertContains(response, "cal-line-today")


class CalendarKindTests(TestCase):
    """Films or series, kept along whichever way the calendar is walked."""

    @classmethod
    def setUpTestData(cls):
        cls.user = User.objects.create_user(username="alice", password="pw")
        soon = timezone.localdate() + datetime.timedelta(days=3)
        movie = Movie.objects.create(tmdb_id=1, title="Dune", overview="", release_date=soon)
        Watchlist.objects.create(user=cls.user, movie=movie)
        show = TvShow.objects.create(tmdb_id=9, title="Severance", next_air_date=soon)
        TvProgress.objects.create(user=cls.user, show=show, state=TvProgress.WATCHING)

    def setUp(self):
        self.client.force_login(self.user)

    def _titles(self, **asked):
        response = self.client.get(
            reverse("actor", args=["alice"]), {"tab": "calendar", "view": "agenda", **asked}
        )
        return [entry["title"] for entry in response.context["calendar"]["entries"]]

    def test_both_kinds_are_drawn_until_one_is_asked_for(self):
        self.assertEqual(sorted(self._titles()), ["Dune", "Severance"])

    def test_a_kind_leaves_only_that_kind(self):
        self.assertEqual(self._titles(kind="movie"), ["Dune"])
        self.assertEqual(self._titles(kind="tv"), ["Severance"])

    def test_a_kind_nobody_minted_is_answered_with_both(self):
        self.assertEqual(sorted(self._titles(kind="podcast")), ["Dune", "Severance"])

    def test_the_kind_is_offered_and_carried_by_every_link(self):
        response = self.client.get(
            reverse("actor", args=["alice"]), {"tab": "calendar", "scope": "watched", "kind": "tv"}
        )

        how = response.context["calendar"]
        carried = "&amp;scope=watched&amp;kind=tv"

        self.assertContains(response, 'name="kind"')
        self.assertContains(response, f'href="?tab=calendar{carried}"')
        self.assertContains(response, f'href="?tab=calendar&amp;view=agenda{carried}"')
        for month in (how["previous_month"], how["next_month"]):
            self.assertContains(response, f'href="?tab=calendar&amp;month={month:%Y-%m}{carried}"')
