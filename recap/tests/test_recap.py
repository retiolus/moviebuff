"""Making a recap of a year, and reading it by its link."""

import datetime

from django.contrib.auth import get_user_model
from django.core.exceptions import ValidationError
from django.test import TestCase
from django.urls import reverse
from django.utils import timezone

from fedi.audience import Visibility
from movies.models import Movie, Watched
from recap.models import Recap
from recap.services import make_recap, revoke_recap

YEAR = 2025
IN_JANUARY = datetime.date(2026, 1, 10)
IN_MARCH = datetime.date(2026, 3, 1)


def at(month, day=1):
    return timezone.make_aware(datetime.datetime(YEAR, month, day, 20))


class MakingTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        cls.user = get_user_model().objects.create_user(username="nina", password="pwd")
        for n in range(5):
            movie = Movie.objects.create(title=f"Film {n}", genres=["Drama"])
            Watched.objects.create(user=cls.user, movie=movie, watched_date=at(n + 1))
        cls.secret = Movie.objects.create(title="Kept to myself")
        Watched.objects.create(
            user=cls.user, movie=cls.secret, watched_date=at(9), visibility=Visibility.DIRECT
        )

    def make(self, audience=Recap.Audience.PUBLIC, today=IN_JANUARY):
        return make_recap(user=self.user, year=YEAR, audience=audience, today=today)

    def test_a_recap_cannot_be_made_before_the_year_is_over(self):
        with self.assertRaises(ValidationError):
            self.make(today=datetime.date(YEAR, 12, 30))

    def test_a_public_recap_leaves_private_entries_out_and_everything_keeps_them(self):
        self.assertEqual(len(self.make().facts["films"]), 5)
        self.assertEqual(len(self.make(Recap.Audience.EVERYTHING).facts["films"]), 6)

    def test_making_it_again_keeps_the_link(self):
        key = self.make().key
        self.assertEqual(self.make(Recap.Audience.EVERYTHING).key, key)
        self.assertEqual(Recap.objects.count(), 1)

    def test_after_january_a_recap_made_is_final(self):
        self.make()
        with self.assertRaises(ValidationError):
            self.make(today=IN_MARCH)

    def test_a_year_with_too_little_in_it_makes_no_recap(self):
        Watched.objects.filter(user=self.user, movie__title="Film 0").delete()
        with self.assertRaises(ValidationError):
            self.make()

    def test_taking_it_back_stops_the_link(self):
        recap = self.make()
        self.assertTrue(revoke_recap(user=self.user, year=YEAR))
        self.assertEqual(self.client.get(recap.get_absolute_url()).status_code, 404)


class ReadingTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        cls.user = get_user_model().objects.create_user(username="omar", password="pwd")
        cls.other = get_user_model().objects.create_user(username="pia", password="pwd")
        for n in range(5):
            movie = Movie.objects.create(title=f"Seen {n}", genres=["Comedy"], runtime="90")
            Watched.objects.create(user=cls.user, movie=movie, watched_date=at(n + 2, 3))
        Watched.objects.create(
            user=cls.user,
            movie=Movie.objects.create(title="Secret film"),
            watched_date=at(8),
            visibility=Visibility.DIRECT,
        )
        cls.recap = make_recap(
            user=cls.user, year=YEAR, audience=Recap.Audience.PUBLIC, today=IN_JANUARY
        )

    def test_anybody_with_the_link_reads_it_and_no_search_engine_keeps_it(self):
        response = self.client.get(self.recap.get_absolute_url())
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response["X-Robots-Tag"], "noindex, noarchive")
        self.assertContains(response, "Seen 0")
        self.assertNotContains(response, "Secret film")
        self.assertNotContains(response, "?tab=watched")

    def test_a_key_nobody_was_given_opens_nothing(self):
        self.assertEqual(self.client.get(reverse("recap", args=["nope-nope"])).status_code, 404)

    def test_only_the_member_manages_their_recap(self):
        self.client.force_login(self.other)
        page = self.client.get(reverse("recap_manage", args=[YEAR]))
        self.assertIsNone(page.context["recap"])
        self.client.post(reverse("recap_revoke", args=[YEAR]))
        self.assertTrue(Recap.objects.filter(pk=self.recap.pk).exists())

    def test_making_it_takes_a_post(self):
        self.client.force_login(self.user)
        self.assertEqual(self.client.get(reverse("recap_make", args=[YEAR])).status_code, 405)

    def test_the_owner_sees_the_link_to_hand_out(self):
        self.client.force_login(self.user)
        response = self.client.get(reverse("recap_manage", args=[YEAR]))
        self.assertContains(response, self.recap.key)
