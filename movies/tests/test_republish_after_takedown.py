"""Saying it again after taking it down.

A member can take a post off their profile, then log the same film again. The
address the first post had now names a deletion every server holding it has
filed, and a peer that has seen the ``Delete`` refuses that id for good. So the
second saying is a new note at a new address, served and delivered like any
other, while the old row goes on recording what was withdrawn.
"""

from django.contrib.auth import get_user_model
from django.test import TestCase
from django.urls import reverse
from django.utils import timezone

from fedi.models import FediActivity
from movies.models import Movie, Watched
from movies.tests.factories import corrected, logged


class RepublishingAfterATakedownTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        cls.user = get_user_model().objects.create_user("dave", password="pwd")
        cls.movie = Movie.objects.create(
            tmdb_id=77, title="Sorcerer", overview="", tmdb_poster_path=""
        )

    def said_again(self, rating):
        """Take a viewing's post off the profile, then grade it on a later visit."""
        watched = logged(user=self.user, movie=self.movie, watched_date=timezone.now())
        self.client.force_login(self.user)
        self.client.post(
            reverse("delete_activity", args=["dave"]), {"note_id": watched.ap_object_id}
        )
        later = Watched.objects.get(pk=watched.pk)
        corrected(later, rating=rating)
        later.refresh_from_db()
        return watched, later

    def test_saying_it_again_is_a_new_note_at_a_new_address(self):
        first, again = self.said_again(5.0)

        self.assertNotEqual(again.ap_object_id, first.ap_object_id)
        self.assertNotEqual(again.activity_id, first.activity_id)
        self.assertIsNone(again.activity.deleted_at)
        self.assertEqual(again.activity.type, "Create")
        self.assertIsNotNone(FediActivity.objects.get(pk=first.activity_id).deleted_at)

    def test_the_new_note_is_served_and_the_old_one_stays_withdrawn(self):
        first, again = self.said_again(4.0)

        response = self.client.get(
            f"/users/{self.user.username}/outbox?page=1",
            headers={"accept": "application/activity+json"},
        )
        self.assertEqual(response.status_code, 200)
        items = response.json()["orderedItems"]
        served = {item["type"]: item["object"] for item in items}
        self.assertEqual(len(items), 2)
        self.assertEqual(served["Create"]["id"], again.ap_object_id)
        self.assertEqual(served["Delete"], first.ap_object_id)
