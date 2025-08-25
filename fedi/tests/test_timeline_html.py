from django.test import TestCase, override_settings
from django.contrib.auth import get_user_model
from movies.models import Movie
from fedi.models import FediActivity
import uuid

@override_settings(
    ACTIVITYPUB_ENABLED=True,
    ACTIVITYPUB_DOMAIN="https://example.com",
    ROOT_URLCONF="moviebuff.urls",
)
class TimelineHTMLTests(TestCase):
    def setUp(self):
        User = get_user_model()
        self.user = User.objects.create_user(username="alice", password="pwd")
        profile = self.user.userprofile
        profile.fedi_enabled = True
        profile.save()
        self.actor = self.user.fediactor
        self.movie = Movie.objects.create(
            tmdb_id=1,
            title="The Film",
            overview="Test",
            release_date="2020-01-01",
            tmdb_poster_path="https://img.example/film.jpg",
        )
        self.note_id = f"https://example.com/notes/{uuid.uuid4()}"
        obj1 = {
            "id": self.note_id,
            "type": "Note",
            "content": "old content",
            "url": f"https://example.com/movies/details/{self.movie.id}",
        }
        payload1 = {
            "@context": ["https://www.w3.org/ns/activitystreams"],
            "id": f"https://example.com/activity/{uuid.uuid4()}",
            "type": "Create",
            "actor": self.actor.actor_id,
            "object": obj1,
        }
        FediActivity.objects.create(
            actor=self.actor, ap_id=payload1["id"], type="Create", payload=payload1
        )
        obj2 = dict(obj1)
        obj2["content"] = "new content"
        payload2 = dict(payload1)
        payload2.update({"id": f"https://example.com/activity/{uuid.uuid4()}", "type": "Update", "object": obj2})
        FediActivity.objects.create(
            actor=self.actor, ap_id=payload2["id"], type="Update", payload=payload2
        )

    def test_actor_html(self):
        response = self.client.get("/users/alice")
        self.assertEqual(response.status_code, 200)
        legacy = self.client.get("/user/alice/")
        self.assertEqual(legacy.status_code, 200)

    def test_actor_json(self):
        response = self.client.get(
            "/users/alice", HTTP_ACCEPT="application/activity+json"
        )
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response["Content-Type"], "application/activity+json")

    def test_outbox_html(self):
        response = self.client.get("/users/alice/outbox")
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, "new content")
        self.assertContains(response, f'href="{self.note_id}"')
        self.assertContains(response, "0 replies")

    def test_profile_activity_permalink(self):
        response = self.client.get("/users/alice?tab=activity")
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, f'href="{self.note_id}"')
        self.assertContains(response, "0 replies")
