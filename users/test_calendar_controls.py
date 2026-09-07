"""What the calendar covers, what shape it takes, and where its dates come from."""

import datetime

from django.contrib.auth.models import User
from django.test import TestCase
from django.urls import reverse
from django.utils import timezone

from movies.models import Movie, Watchlist
from users.models import UserProfile


class CalendarControlsTests(TestCase):
    def setUp(self):
        self.user = User.objects.create_user(username="alice", password="pw")
        self.client.force_login(self.user)
        self.soon = timezone.localdate() + datetime.timedelta(days=3)

    def _page(self, **asked):
        return self.client.get(reverse("actor", args=["alice"]), {"tab": "calendar", **asked})

    def test_it_opens_on_the_agenda(self):
        self.assertEqual(self._page().context["calendar"]["view"], "agenda")

    def test_a_view_nobody_minted_answers_with_the_agenda(self):
        self.assertEqual(self._page(view="spiral").context["calendar"]["view"], "agenda")

    def test_the_month_draws_a_grid_of_whole_weeks(self):
        grid = self._page(view="month").context["calendar"]["grid"]

        self.assertEqual(len(grid["heads"]), 7)
        self.assertTrue(all(len(week) == 7 for week in grid["weeks"]))

    def test_the_toggle_carries_the_scopes_across(self):
        response = self._page(scope="watched")

        self.assertContains(response, "view=month&amp;scope=watched")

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

        self.assertContains(self._page(), "Later")
        self.assertNotContains(self._page(view="month"), ">Later<")

    def test_a_crowded_day_says_how_many_more_it_holds(self):
        for number in range(6):
            movie = Movie.objects.create(
                tmdb_id=number + 1, title=f"Film {number}", overview="", release_date=self.soon
            )
            Watchlist.objects.create(user=self.user, movie=movie)

        self.assertContains(self._page(view="month"), "more")


class SaidInMoreThanColourTests(TestCase):
    """Nothing on this page may be carried by an ink and nothing else."""

    def setUp(self):
        self.user = User.objects.create_user(username="alice", password="pw")
        self.client.force_login(self.user)
        self.soon = timezone.localdate() + datetime.timedelta(days=3)
        movie = Movie.objects.create(
            tmdb_id=1, title="Dune: Part Three", overview="", release_date=self.soon
        )
        Watchlist.objects.create(user=self.user, movie=movie)

    def _page(self, **asked):
        return self.client.get(reverse("actor", args=["alice"]), {"tab": "calendar", **asked})

    def test_a_pill_says_which_shelf_it_is_on_where_a_pointer_can_read_it(self):
        # The agenda has a badge for this; a grid cell has no room for one, and
        # a pill that said it only in ink would say nothing to a reader who
        # cannot tell the three inks apart.
        response = self._page(view="month")

        self.assertContains(response, "Dune: Part Three · In cinemas · Watchlist")

    def test_a_day_of_the_month_either_side_names_its_month(self):
        # Below 576px the empty cells are gone and the grid is a column, so two
        # cells reading the same number would sit one above the other told apart
        # by a tint alone.
        grid = self._page(view="month").context["calendar"]["grid"]
        outside = [day for week in grid["weeks"] for day in week if not day["in_month"]]

        self.assertTrue(outside)
        self.assertContains(self._page(view="month"), outside[0]["day"].strftime("%b"))

    def test_the_agenda_marks_today(self):
        # It opens a week in the past, so a reader scrolling it needs somewhere
        # to come back to.
        Movie.objects.filter(tmdb_id=1).update(release_date=timezone.localdate())

        response = self._page()

        self.assertContains(response, "cal-line-today")
