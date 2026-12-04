"""What the calendar covers, what shape it takes, and where its dates come from."""

import calendar
import datetime

from django.contrib.auth.models import User
from django.test import TestCase
from django.urls import reverse
from django.utils import timezone

from movies.models import Movie, Watched, Watchlist
from tv.models import TvProgress, TvShow, TvWatchlist
from users.models import UserProfile


def _a_month_starting_mid_week():
    """The first month that starts mid-week in English and French: its grid draws prior days."""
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
        # The server is never told the screen width: both shapes go out.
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
        self.assertNotContains(response, "cal-auto")

    def test_the_month_asked_for_is_still_the_agenda_on_a_phone(self):
        """A phone reads the calendar as the agenda: the width still decides."""
        response = self._page(view="month")

        self.assertEqual(response.context["calendar"]["view"], "auto")
        self.assertContains(response, "cal-auto")
        self.assertContains(response, "cal-shape-agenda")

    def test_a_phone_is_not_offered_a_shape_to_switch_to(self):
        self.assertContains(self._page(), "cal-shape-toggle")

    def test_a_view_nobody_minted_leaves_the_width_to_decide(self):
        self.assertEqual(self._page(view="spiral").context["calendar"]["view"], "auto")

    def test_picking_keeps_the_shape_that_was_asked_for(self):
        # Keeps "no shape asked for" too, or a filter on a phone would pin a shape.
        self.assertNotContains(self._page(), 'name="view"')
        self.assertContains(self._page(view="agenda"), 'name="view" value="agenda"')

    def test_the_month_draws_a_grid_of_whole_weeks(self):
        grid = self._page().context["calendar"]["grid"]

        self.assertEqual(len(grid["heads"]), 7)
        self.assertTrue(all(len(week) == 7 for week in grid["weeks"]))

    def test_the_toggle_carries_the_choices_across(self):
        response = self._page(picked="1", release="cinema", shelf="watched")

        self.assertContains(
            response, "view=agenda&amp;picked=1&amp;release=cinema&amp;shelf=watched"
        )

    def test_walking_the_months_leaves_the_width_to_decide(self):
        response = self._page()
        following = response.context["calendar"]["next_month"].strftime("%Y-%m")

        self.assertContains(response, f'href="?tab=calendar&amp;month={following}"')

    def test_the_agenda_is_not_stretched_by_the_month_beside_it(self):
        # Both shapes share one fetch; the list must not grow to the grid's window.
        long_ago = timezone.localdate().replace(day=1) - datetime.timedelta(days=120)
        movie = Movie.objects.create(
            tmdb_id=42, title="Back Then", overview="", release_date=long_ago
        )
        # Watched: a film of the watchlist already opened is dropped before either shape sees it.
        Watched.objects.create(user=self.user, movie=movie, watched_date=timezone.now())

        how = self._page(
            month=long_ago.strftime("%Y-%m"), picked="1", release="cinema", shelf="watched"
        ).context["calendar"]

        self.assertEqual(how["view"], "auto")
        self.assertEqual(how["holds_month"], 1)
        self.assertEqual(how["holds_agenda"], 0)

    def test_a_shelf_nobody_offers_is_dropped(self):
        how = self._page(picked="1", shelf=["dropped"]).context["calendar"]

        self.assertEqual(how["shelves"], ())

    def test_a_month_nobody_minted_falls_back_to_this_one(self):
        how = self._page(view="month", month="banana").context["calendar"]

        self.assertEqual(how["month"], timezone.localdate().replace(day=1))
        self.assertTrue(how["on_this_month"])

    def test_the_page_says_which_country_its_dates_are_for(self):
        UserProfile.objects.filter(user=self.user).update(country="BE")

        response = self._page()

        self.assertContains(response, "Belgium")
        self.assertContains(response, "🇧🇪")

    def test_the_choices_are_a_plain_form_that_works_without_a_script(self):
        response = self._page()

        for field in ('name="picked"', 'name="release" value="cinema"', 'name="shelf"'):
            self.assertContains(response, field)
        self.assertContains(response, "shelf-controls-apply")

    def test_a_short_word_for_a_phone_keeps_the_full_name_for_assistive_technology(self):
        response = self._page()

        self.assertContains(response, 'aria-label="In cinemas"')
        self.assertContains(response, '<span class="cal-choice-short">Cinema</span>')

    def test_a_pick_says_what_it_shows_and_leads_back_to_the_saved_choices(self):
        page = self._page()
        self.assertContains(page, '<span class="shelf-settings-summary">Filter</span>')
        self.assertNotContains(page, "cal-choices-reset")

        page = self._page(picked="1", release="cinema", shelf=["watched", "watchlist"])

        self.assertEqual(
            [str(part) for part in page.context["calendar"]["summary"]],
            ["In cinemas", "Watchlist", "Watched"],
        )
        self.assertContains(
            page, '<a class="btn btn-sm btn-link cal-choices-reset" href="?tab=calendar">'
        )

    def test_an_empty_month_says_so_in_its_own_words(self):
        self.assertContains(self._page(view="month"), "Nothing this month")

    def test_the_month_only_covers_the_weeks_it_draws(self):
        # The agenda rolls forward a year; the grid stops at its edges: no shared window.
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
        # A grid cell has no room for the agenda's badge: ink alone says nothing to some readers.
        response = self._page(view="month", month=self.soon.strftime("%Y-%m"))

        self.assertContains(response, "Dune: Part Three · In cinemas · Watchlist")

    def test_a_day_of_the_month_either_side_names_its_month(self):
        # Else only a tint separates the 30th of August from the 30th of September; a month that
        # fills its weeks exactly has no such day, so start mid-week.
        response = self._page(view="month", month=_a_month_starting_mid_week().strftime("%Y-%m"))
        grid = response.context["calendar"]["grid"]
        outside = [day for week in grid["weeks"] for day in week if not day["in_month"]]

        self.assertTrue(outside)
        self.assertContains(response, outside[0]["day"].strftime("%b"))

    def test_the_agenda_marks_today(self):
        # It opens a week in the past: a reader needs somewhere to come back to.
        Movie.objects.filter(tmdb_id=1).update(release_date=timezone.localdate())

        response = self._page()

        self.assertContains(response, "cal-line-today")


class CalendarChoicesTests(TestCase):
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
        return sorted(entry["title"] for entry in response.context["calendar"]["entries"])

    def test_the_saved_choices_decide_until_the_page_picks_for_a_moment(self):
        self.assertEqual(self._titles(), ["Dune", "Severance"])
        saved = {"releases": ["broadcast"], "shelves": ["watching", "watchlist"]}
        UserProfile.objects.filter(user=self.user).update(calendar_choices=saved)

        self.assertEqual(self._titles(), ["Severance"])
        self.assertEqual(self._titles(picked="1", release="cinema", shelf="watchlist"), ["Dune"])
        self.assertEqual(UserProfile.objects.get(user=self.user).calendar_choices, saved)

    def test_a_series_on_the_watchlist_is_there_from_the_start(self):
        later = TvShow.objects.create(
            tmdb_id=10, title="Pluribus", next_air_date=timezone.localdate()
        )
        TvWatchlist.objects.create(user=self.user, show=later)

        self.assertEqual(self._titles(), ["Dune", "Pluribus", "Severance"])

    def test_an_address_from_before_the_choices_reads_the_saved_ones(self):
        self.assertEqual(self._titles(kind="movie", scope="watched"), ["Dune", "Severance"])

    def test_the_pick_is_carried_by_every_link(self):
        response = self.client.get(
            reverse("actor", args=["alice"]),
            {"tab": "calendar", "picked": "1", "release": "broadcast", "shelf": "watching"},
        )

        how = response.context["calendar"]
        carried = "&amp;picked=1&amp;release=broadcast&amp;shelf=watching"

        self.assertContains(response, f'href="?tab=calendar{carried}"')
        self.assertContains(response, f'href="?tab=calendar&amp;view=agenda{carried}"')
        for month in (how["previous_month"], how["next_month"]):
            self.assertContains(response, f'href="?tab=calendar&amp;month={month:%Y-%m}{carried}"')
