"""The January banner telling a member last year's recap is ready."""

import datetime
from unittest import mock

from django.contrib.auth import get_user_model
from django.test import TestCase
from django.urls import reverse
from django.utils import timezone

from movies.models import Movie, Watched
from recap.models import BannerDismissal, Recap
from recap.selectors import banner_year

YEAR = 2025
IN_JANUARY = datetime.date(2026, 1, 12)


def at(month):
    return timezone.make_aware(datetime.datetime(YEAR, month, 3, 20))


class BannerTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        cls.user = get_user_model().objects.create_user(username="tess", password="pwd")
        for n in range(5):
            movie = Movie.objects.create(title=f"Seen {n}", tmdb_poster_path=f"/p{n}.jpg")
            Watched.objects.create(user=cls.user, movie=movie, watched_date=at(n + 1))

    def page(self, today=IN_JANUARY):
        self.client.force_login(self.user)
        with mock.patch("recap.context_processors.timezone.localdate", return_value=today):
            return self.client.get(reverse("search"))

    def test_in_january_a_member_with_a_year_worth_a_recap_is_told(self):
        response = self.page()
        self.assertContains(response, 'id="recap-banner"')
        self.assertContains(response, "?tab=year&amp;year=2025")
        self.assertContains(response, "recap/banner.css")
        self.assertContains(response, "recap-banner-fan")
        self.assertEqual(response.content.count(b'class="is-'), 3)

    def test_outside_january_nobody_is_told(self):
        self.assertNotContains(self.page(datetime.date(2026, 2, 1)), 'id="recap-banner"')

    def test_a_year_with_too_little_in_it_is_not_announced(self):
        Watched.objects.filter(movie__title="Seen 0").delete()
        self.assertIsNone(banner_year(self.user, IN_JANUARY))

    def test_a_member_who_made_the_recap_already_knows(self):
        Recap.objects.create(
            user=self.user, year=YEAR, key="known-key", facts={}, made_at=timezone.now()
        )
        self.assertIsNone(banner_year(self.user, IN_JANUARY))

    def test_closing_it_keeps_it_closed(self):
        self.client.force_login(self.user)
        response = self.client.post(
            reverse("recap_banner_dismiss", args=[YEAR]), {"next": "/search/"}
        )
        self.assertRedirects(response, "/search/", fetch_redirect_response=False)
        self.assertTrue(BannerDismissal.objects.filter(user=self.user, year=YEAR).exists())
        self.assertNotContains(self.page(), 'id="recap-banner"')

    def test_closing_it_in_place_answers_with_nothing(self):
        self.client.force_login(self.user)
        response = self.client.post(
            reverse("recap_banner_dismiss", args=[YEAR]), HTTP_HX_REQUEST="true"
        )
        self.assertEqual((response.status_code, response.content), (200, b""))

    def test_closing_it_twice_is_harmless_and_a_foreign_next_is_ignored(self):
        self.client.force_login(self.user)
        url = reverse("recap_banner_dismiss", args=[YEAR])
        self.client.post(url)
        response = self.client.post(url, {"next": "https://elsewhere.example/"})
        self.assertRedirects(response, "/", fetch_redirect_response=False)
        self.assertEqual(BannerDismissal.objects.filter(user=self.user).count(), 1)

    def test_somebody_signed_out_sees_no_banner(self):
        with mock.patch("recap.context_processors.timezone.localdate", return_value=IN_JANUARY):
            response = self.client.get(reverse("search"))
        self.assertNotContains(response, 'id="recap-banner"')
