"""The banner telling a member their recap of a year can be made, or made again."""

import datetime
from unittest import mock

from django.contrib.auth import get_user_model
from django.test import TestCase
from django.urls import reverse
from django.utils import timezone

from movies.models import Movie, Watched
from recap.models import BannerDismissal, Recap
from recap.selectors import banner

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

    def test_the_banner_stands_from_1_december_to_31_january(self):
        for today, told in (
            (datetime.date(YEAR, 11, 30), False),
            (datetime.date(YEAR, 12, 1), True),
            (datetime.date(YEAR + 1, 1, 31), True),
            (datetime.date(YEAR + 1, 2, 1), False),
        ):
            with self.subTest(today=today):
                response = self.page(today)
                if told:
                    self.assertContains(response, "Your 2025 in movies and series is ready.")
                else:
                    self.assertNotContains(response, 'id="recap-banner"')

    def test_in_january_a_recap_made_in_december_is_offered_once_to_update(self):
        december = timezone.make_aware(datetime.datetime(YEAR, 12, 3, 20))
        # Closed in December from a page left open while the recap was made.
        closed = BannerDismissal.objects.create(user=self.user, year=YEAR)
        BannerDismissal.objects.filter(pk=closed.pk).update(
            created_at=december + datetime.timedelta(hours=1)
        )
        Recap.objects.create(user=self.user, year=YEAR, key="december", facts={}, made_at=december)
        self.assertNotContains(self.page(datetime.date(YEAR, 12, 20)), 'id="recap-banner"')
        response = self.page()
        self.assertContains(response, "Your 2025 recap stops at 3 December.")
        self.assertContains(response, reverse("recap_manage", args=[YEAR]))
        self.client.post(reverse("recap_banner_dismiss", args=[YEAR]))
        self.assertNotContains(self.page(), 'id="recap-banner"')

    def test_the_pages_it_leads_to_do_without_it(self):
        self.client.force_login(self.user)
        for url, asked in (
            (reverse("actor", args=["tess"]), {"tab": "year"}),
            (reverse("recap_manage", args=[YEAR]), {}),
        ):
            with (
                self.subTest(url=url),
                mock.patch("recap.context_processors.timezone.localdate", return_value=IN_JANUARY),
            ):
                self.assertNotContains(self.client.get(url, asked), 'id="recap-banner"')

    def test_a_year_with_too_little_in_it_is_not_announced(self):
        Watched.objects.filter(movie__title="Seen 0").delete()
        self.assertIsNone(banner(self.user, IN_JANUARY))

    def test_a_member_who_made_the_recap_already_knows(self):
        Recap.objects.create(
            user=self.user, year=YEAR, key="known-key", facts={}, made_at=timezone.now()
        )
        self.assertIsNone(banner(self.user, IN_JANUARY))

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
