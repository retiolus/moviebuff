"""A film nobody can have seen yet cannot be marked watched or rated, by view as well as page."""

import datetime

from django.contrib.auth import get_user_model
from django.test import TestCase
from django.urls import reverse
from django.utils import timezone

from moviebuff.viewings import EARLY_SCREENINGS
from movies.models import MovieRelease, Watched
from movies.selectors import may_be_logged
from movies.tests.test_logging import complete_movie


class HasComeOutTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        cls.today = timezone.localdate()
        cls.ahead = cls.today + EARLY_SCREENINGS + datetime.timedelta(days=1)
        cls.behind = cls.today - datetime.timedelta(days=40)

    def test_a_film_may_be_logged_from_the_press_screenings_before_it_opens(self):
        soon = complete_movie(release_date=self.today + EARLY_SCREENINGS)
        later = complete_movie(tmdb_id=551, release_date=self.ahead)
        self.assertTrue(may_be_logged(soon))
        self.assertFalse(may_be_logged(later))

    def test_a_film_released_today_is_out(self):
        self.assertTrue(may_be_logged(complete_movie(release_date=self.today)))

    def test_a_film_dated_nowhere_counts_as_out(self):
        self.assertTrue(may_be_logged(complete_movie(release_date=None)))

    def test_a_festival_digital_or_physical_release_already_passed_is_enough(self):
        festival = complete_movie(
            tmdb_id=552, release_date=self.ahead, first_shown_date=self.behind
        )
        digital = complete_movie(release_date=self.ahead, digital_release_date=self.behind)
        physical = complete_movie(
            tmdb_id=551, release_date=self.ahead, physical_release_date=self.behind
        )
        self.assertTrue(may_be_logged(festival))
        self.assertTrue(may_be_logged(digital))
        self.assertTrue(may_be_logged(physical))

    def test_a_release_in_one_country_is_enough(self):
        movie = complete_movie(release_date=self.ahead)
        MovieRelease.objects.create(
            movie=movie, country="DE", kind=MovieRelease.CINEMA, day=self.behind
        )
        self.assertTrue(may_be_logged(movie))


class TheFilmViewsRefuseTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        cls.user = get_user_model().objects.create_user("alice", password="pwd")
        cls.movie = complete_movie(release_date=timezone.localdate() + EARLY_SCREENINGS * 2)

    def setUp(self):
        self.client.force_login(self.user)

    def test_mark_watched_today_writes_nothing(self):
        response = self.client.post(reverse("add_watched", args=[self.movie.id]), follow=True)

        self.assertFalse(Watched.objects.exists())
        self.assertContains(response, "This is not out yet.")

    def test_the_log_form_is_refused(self):
        url = reverse("add_to_watched", args=[self.movie.id])
        response = self.client.post(url, {"watched_date": "", "rating": "4.0"}, follow=True)

        self.assertFalse(Watched.objects.exists())
        self.assertContains(response, "This is not out yet.")

    def test_a_member_who_already_logged_it_keeps_their_way_back(self):
        entry = Watched.objects.create(
            user=self.user, movie=self.movie, watched_date=None, watched_precision="unknown"
        )
        url = reverse("edit_watched", args=[entry.id])
        self.client.post(url, {"watched_date": "", "rating": "3.0", "review": ""})

        entry.refresh_from_db()
        self.assertEqual(entry.rating, 3.0)

    def test_a_second_press_on_a_film_already_logged_is_no_refusal(self):
        Watched.objects.create(user=self.user, movie=self.movie, watched_date=timezone.now())

        response = self.client.post(reverse("add_watched", args=[self.movie.id]), follow=True)

        self.assertNotContains(response, "This is not out yet.")
        self.assertEqual(Watched.objects.filter(user=self.user).count(), 1)

    def test_the_page_offers_the_watchlist_and_no_way_to_mark_it(self):
        body = self.client.get(self.movie.get_absolute_url()).content.decode()

        self.assertIn("This is not out yet, so there is nothing to mark watched.", body)
        self.assertIn("Not watched", body)
        self.assertNotIn("state-watched", body)
        self.assertNotIn(reverse("add_watched", args=[self.movie.id]), body)
        self.assertNotIn(reverse("add_to_watched", args=[self.movie.id]), body)
        self.assertIn(reverse("add_watchlist", args=[self.movie.id]), body)
