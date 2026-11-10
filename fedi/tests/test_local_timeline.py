import uuid

from django.contrib.auth import get_user_model
from django.test import TestCase, override_settings

from fedi.models import FediActivity
from movies.models import Movie


@override_settings(
    ACTIVITYPUB_ENABLED=True,
    ACTIVITYPUB_DOMAIN="https://example.com",
    ROOT_URLCONF="moviebuff.urls",
)
class LocalTimelineTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        User = get_user_model()
        cls.user = User.objects.create_user(username="alice", password="pwd")
        profile = cls.user.userprofile
        profile.fedi_enabled = True
        profile.save()
        cls.actor = cls.user.fediactor
        movie = Movie.objects.create(
            tmdb_id=1,
            title="The Movie",
            overview="Test",
            release_date="2020-01-01",
            tmdb_poster_path="https://img.example/movie.jpg",
        )
        note_id = f"https://example.com/notes/{uuid.uuid4()}"
        obj = {
            "id": note_id,
            "type": "Note",
            "content": "hello content",
            "url": f"https://example.com/movies/details/{movie.id}",
        }
        payload = {
            "@context": ["https://www.w3.org/ns/activitystreams"],
            "id": f"https://example.com/activity/{uuid.uuid4()}",
            "type": "Create",
            "actor": cls.actor.actor_id,
            "object": obj,
        }
        FediActivity.objects.create(
            actor=cls.actor, ap_id=payload["id"], type="Create", payload=payload
        )
        cls.note_id = note_id

    def test_local_timeline_html(self):
        response = self.client.get("/local")
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, "hello content")
        self.assertContains(response, f'href="{self.note_id}"')
        self.assertContains(response, "@alice")
