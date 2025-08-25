from django.contrib.auth.models import User
from django.test import TestCase
from django.urls import reverse
from django.utils import timezone

from .models import Movie, Watched
from fedi.models import FediActivity
from fedi.utils_actor import ensure_activitypub_identity
import uuid


class MovieDetailsWatchedTests(TestCase):
    def setUp(self):
        self.user = User.objects.create_user(username="user", password="pass")
        ensure_activitypub_identity(self.user, expose=True)
        self.actor = self.user.fediactor
        self.movie = Movie.objects.create(
            tmdb_id=1,
            title="Test Movie",
            overview="Overview",
            release_date="2020-01-01",
            tmdb_poster_path="/test.jpg",
            original_language="en",
            budget="0",
            runtime="0",
            tmdb_vote_average=1,
            tmdb_vote_count=1,
            imdb_id="tt123",
            last_updated=int(timezone.now().timestamp()),
        )
        self.client.login(username="user", password="pass")

    def test_add_watched_button_when_not_watched(self):
        url = reverse("movie_details", args=[self.movie.id])
        response = self.client.get(url)
        self.assertContains(response, "Add to Watched")

    def test_remove_watched_button_when_watched(self):
        Watched.objects.create(user=self.user, movie=self.movie, watched_date=timezone.now())
        url = reverse("movie_details", args=[self.movie.id])
        response = self.client.get(url)
        self.assertContains(response, "Remove from Watched")

    def test_user_activity_shows_reply_count(self):
        watched = Watched.objects.create(
            user=self.user,
            movie=self.movie,
            watched_date=timezone.now(),
            review="Nice",
        )
        note_id = f"https://example.com/notes/{uuid.uuid4()}"
        payload = {
            "@context": ["https://www.w3.org/ns/activitystreams"],
            "id": f"https://example.com/activity/{uuid.uuid4()}",
            "type": "Create",
            "actor": self.actor.actor_id,
            "object": {
                "id": note_id,
                "type": "Note",
                "content": "Nice",
                "url": f"https://example.com/movies/details/{self.movie.id}",
            },
        }
        act = FediActivity.objects.create(
            actor=self.actor, ap_id=payload["id"], type="Create", payload=payload
        )
        watched.activity = act
        watched.ap_object_id = note_id
        watched.save()
        url = reverse("movie_details", args=[self.movie.id])
        response = self.client.get(url)
        self.assertContains(response, "0 replies")
