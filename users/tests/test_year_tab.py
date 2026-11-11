"""The year tab on a member's own page, and the watched shelf narrowed to a year."""

import datetime

from django.contrib.auth.models import User
from django.test import TestCase
from django.urls import reverse
from django.utils import timezone

from fedi.audience import Visibility
from movies.models import Movie, Watched


def at(year, month=1, day=1):
    return timezone.make_aware(datetime.datetime(year, month, day, 20))


class YearTabTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        cls.user = User.objects.create_user(username="alice", password="pw")
        User.objects.create_user(username="bob", password="pw")
        cls.year = timezone.localdate().year - 1
        cls.rewatched = Movie.objects.create(title="Rewatched", genres=["Drama"])
        cls.first = Movie.objects.create(title="First time", genres=["Animation"], runtime="90")
        cls.secret = Movie.objects.create(title="Kept to myself", genres=["Comedy"])
        Watched.objects.create(user=cls.user, movie=cls.rewatched, watched_date=at(cls.year - 3))
        Watched.objects.create(user=cls.user, movie=cls.rewatched, watched_date=at(cls.year, 5))
        Watched.objects.create(
            user=cls.user, movie=cls.first, watched_date=at(cls.year, 6, 2), rating=4.5
        )
        Watched.objects.create(
            user=cls.user,
            movie=cls.secret,
            watched_date=at(cls.year, 7),
            visibility=Visibility.DIRECT,
        )

    def _page(self, username="alice", **asked):
        return self.client.get(reverse("actor", args=[username]), {"tab": "year", **asked})

    def test_the_owner_reads_the_year_with_their_private_entries_counted(self):
        self.client.force_login(self.user)
        response = self._page(year=self.year)
        self.assertEqual(response.status_code, 200)
        drawn = response.context["year"]
        self.assertEqual(drawn["year"], self.year)
        self.assertEqual(drawn["totals"]["films"], 2)
        self.assertContains(response, "First time")
        self.assertContains(response, 'href="?tab=year"')

    def test_anybody_else_is_sent_back_to_the_activity_tab(self):
        self.client.force_login(User.objects.get(username="bob"))
        response = self._page()
        self.assertIsNone(response.context["year"])
        self.assertNotContains(response, 'href="?tab=year"')

    def test_a_year_nobody_logged_in_falls_back_to_this_one(self):
        self.client.force_login(self.user)
        self.assertEqual(self._page(year="1901").context["year"]["year"], timezone.localdate().year)

    def test_the_watched_shelf_narrowed_to_a_year_keeps_what_was_first_seen_in_it(self):
        self.client.force_login(self.user)
        response = self.client.get(
            reverse("actor", args=["alice"]), {"tab": "watched", "year": self.year}
        )
        titles = {card["title"] for card in response.context["page_obj"].object_list}
        self.assertEqual(titles, {"First time", "Kept to myself"})
        self.assertIn(self.year - 3, response.context["shelf"]["years"])

    def test_a_visitor_narrowing_by_year_sees_no_private_entry(self):
        response = self.client.get(
            reverse("actor", args=["alice"]), {"tab": "watched", "year": self.year}
        )
        titles = {card["title"] for card in response.context["page_obj"].object_list}
        self.assertEqual(titles, {"First time"})
