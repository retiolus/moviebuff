"""Saying it again after taking it down.

A member can take a post off their profile, then log the same film again. The
activity row is reused for the second saying — it is the one the viewing points
at — and it was still wearing the mark the takedown left on it. Nothing served
it, nothing delivered it, and nothing said why: the row was withdrawn and the
member was writing into it.

Harmless for as long as nothing read that mark. What reads it now is the guard
that stops a withdrawn post going back on the wire, which is exactly the guard
that must not swallow a post being written afresh.
"""

from django.contrib.auth import get_user_model
from django.test import TestCase
from django.utils import timezone

from fedi.models import FediActivity
from movies.models import Movie, Watched


class RepublishingAfterATakedownTests(TestCase):
    def setUp(self):
        self.user = get_user_model().objects.create_user("dave", password="pwd")
        self.movie = Movie.objects.create(
            tmdb_id=77, title="Sorcerer", overview="", tmdb_poster_path=""
        )

    def taken_down(self):
        """A viewing whose activity has been withdrawn from the profile."""
        watched = Watched.objects.create(
            user=self.user, movie=self.movie, watched_date=timezone.now()
        )
        FediActivity.objects.filter(pk=watched.activity_id).update(
            deleted_at=timezone.now(), visibility="deleted"
        )
        return watched

    def test_saying_it_again_lifts_the_mark_the_takedown_left(self):
        watched = self.taken_down()

        watched.rating = 5.0
        watched.save()

        activity = FediActivity.objects.get(pk=watched.activity_id)
        self.assertIsNone(activity.deleted_at, "the row is still marked withdrawn")
        self.assertEqual(activity.visibility, "public")

    def test_the_note_is_served_again(self):
        watched = self.taken_down()

        watched.rating = 4.0
        watched.save()

        response = self.client.get(
            f"/users/{self.user.username}/outbox?page=1",
            headers={"accept": "application/activity+json"},
        )
        self.assertEqual(response.status_code, 200)
        self.assertEqual(len(response.json()["orderedItems"]), 1)
