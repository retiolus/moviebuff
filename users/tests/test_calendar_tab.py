"""The Calendar tab on a member's own library."""

import datetime

from django.contrib.auth.models import User
from django.test import TestCase
from django.urls import reverse
from django.utils import timezone

from movies.models import Movie, MovieRelease, Watchlist
from tv.models import TvEpisode, TvProgress, TvSeason, TvShow
from users.models import UserProfile


class CalendarTabTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        cls.user = User.objects.create_user(username="alice", password="pw")
        cls.soon = timezone.localdate() + datetime.timedelta(days=10)

    def setUp(self):
        self.client.force_login(self.user)

    def _page(self, username="alice", **asked):
        return self.client.get(reverse("actor", args=[username]), {"tab": "calendar", **asked})

    def test_the_tab_is_offered_on_your_own_page(self):
        response = self.client.get(reverse("actor", args=["alice"]))

        self.assertContains(response, "?tab=calendar")

    def test_a_stranger_is_not_offered_it_and_cannot_ask_for_it(self):
        User.objects.create_user(username="bob", password="pw")

        offered = self.client.get(reverse("actor", args=["bob"]))
        self.assertNotContains(offered, "?tab=calendar")

        # Hiding the tab is decoration; the guard is what makes it private.
        asked = self._page(username="bob")
        self.assertEqual(asked.context["active_tab"], "activity")

    def test_an_empty_calendar_says_what_would_fill_it(self):
        response = self._page()

        self.assertContains(response, "Nothing coming up")

    def test_a_film_still_to_come_says_when_and_in_what_form(self):
        movie = Movie.objects.create(
            tmdb_id=1, title="Dune: Part Three", overview="", release_date=self.soon
        )
        Watchlist.objects.create(user=self.user, movie=movie)

        response = self._page()

        self.assertContains(response, "Dune: Part Three")
        self.assertContains(response, "In cinemas")
        # No per-country row for it, so the page must not imply there is one.
        self.assertContains(response, "first anywhere")

    def test_a_date_for_the_reader_country_flies_its_flag_instead(self):
        UserProfile.objects.filter(user=self.user).update(country="FR")
        movie = Movie.objects.create(
            tmdb_id=1, title="Dune: Part Three", overview="", release_date=self.soon
        )
        Watchlist.objects.create(user=self.user, movie=movie)
        MovieRelease.objects.create(
            movie=movie, country="FR", kind=MovieRelease.CINEMA, day=self.soon
        )

        response = self._page()

        self.assertContains(response, "🇫🇷")
        self.assertNotContains(response, "first anywhere")

    def test_an_episode_says_which_one_it_is(self):
        show = TvShow.objects.create(tmdb_id=9, title="Severance")
        season = TvSeason.objects.create(show=show, season_number=3)
        TvProgress.objects.create(user=self.user, show=show, state=TvProgress.WATCHING)
        TvEpisode.objects.create(season=season, episode_number=2, air_date=self.soon)

        response = self._page()

        self.assertContains(response, "S03E02")
        self.assertContains(response, "On air")

    def test_the_shelf_is_said_in_words_and_not_only_in_colour(self):
        movie = Movie.objects.create(
            tmdb_id=1, title="Dune: Part Three", overview="", release_date=self.soon
        )
        Watchlist.objects.create(user=self.user, movie=movie)

        response = self._page()

        self.assertContains(response, "state-badge state-watchlist")

    def test_a_continuation_reprints_the_day_it_starts_on(self):
        # The agenda is a flat list and the day is blanked where it repeats the
        # line above *within the slice*, so a second page must not open on a
        # line with no date at all.
        for number in range(35):
            movie = Movie.objects.create(
                tmdb_id=number + 1, title=f"Film {number:02d}", overview="", release_date=self.soon
            )
            Watchlist.objects.create(user=self.user, movie=movie)

        second = self._page(page=2)

        self.assertEqual(second.context["calendar"]["entries"][0]["repeats_day"], False)

    def test_the_calendar_stylesheet_comes_with_every_page_that_offers_the_tab(self):
        User.objects.create_user(username="bob", password="pw")

        # Opened in place from another tab, the calendar keeps the head it found.
        self.assertContains(self.client.get(reverse("actor", args=["alice"])), "users/calendar.css")
        self.assertNotContains(
            self.client.get(reverse("actor", args=["bob"])), "users/calendar.css"
        )
