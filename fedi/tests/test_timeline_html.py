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
class TimelineHTMLTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        User = get_user_model()
        cls.user = User.objects.create_user(username="alice", password="pwd")
        profile = cls.user.userprofile
        profile.fedi_enabled = True
        profile.save()
        cls.actor = cls.user.fediactor
        cls.movie = Movie.objects.create(
            tmdb_id=1,
            title="The Movie",
            overview="Test",
            release_date="2020-01-01",
            tmdb_poster_path="https://img.example/movie.jpg",
        )
        cls.note_id = f"https://example.com/notes/{uuid.uuid4()}"
        obj1 = {
            "id": cls.note_id,
            "type": "Note",
            "content": "old content",
            "url": f"https://example.com/movies/details/{cls.movie.id}",
        }
        payload1 = {
            "@context": ["https://www.w3.org/ns/activitystreams"],
            "id": f"https://example.com/activity/{uuid.uuid4()}",
            "type": "Create",
            "actor": cls.actor.actor_id,
            "object": obj1,
        }
        FediActivity.objects.create(
            actor=cls.actor, ap_id=payload1["id"], type="Create", payload=payload1
        )
        obj2 = dict(obj1)
        obj2["content"] = "new content"
        payload2 = dict(payload1)
        payload2.update(
            {"id": f"https://example.com/activity/{uuid.uuid4()}", "type": "Update", "object": obj2}
        )
        FediActivity.objects.create(
            actor=cls.actor, ap_id=payload2["id"], type="Update", payload=payload2
        )

    def test_actor_html(self):
        response = self.client.get("/users/alice")
        self.assertEqual(response.status_code, 200)
        legacy = self.client.get("/user/alice/")
        self.assertEqual(legacy.status_code, 200)

    def test_actor_json(self):
        response = self.client.get("/users/alice", HTTP_ACCEPT="application/activity+json")
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response["Content-Type"], "application/activity+json")
        self.assertEqual(response["Cache-Control"], "public, max-age=60, stale-while-revalidate=60")

    def test_outbox_html(self):
        response = self.client.get("/users/alice/outbox")
        self.assertRedirects(response, "/users/alice?tab=activity")

    def test_profile_activity_permalink(self):
        response = self.client.get("/users/alice?tab=activity")
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, f'href="{self.note_id}"')
        self.assertContains(response, "0 replies")

    def test_a_long_post_folds_on_the_profile_and_opens_whole_on_its_own_page(self):
        note_id = f"https://example.com/notes/{uuid.uuid4()}"
        words = " ".join(f"w{number}" for number in range(200))
        payload = {
            "@context": ["https://www.w3.org/ns/activitystreams"],
            "id": f"https://example.com/activity/{uuid.uuid4()}",
            "type": "Create",
            "actor": self.actor.actor_id,
            "object": {"id": note_id, "type": "Note", "content": f"<p>{words}</p>"},
        }
        FediActivity.objects.create(
            actor=self.actor, ap_id=payload["id"], type="Create", payload=payload
        )

        profile = self.client.get("/users/alice?tab=activity")
        own_page = self.client.get(note_id.removeprefix("https://example.com"))

        self.assertContains(profile, "long-text-fold")
        self.assertContains(own_page, "w199")
        self.assertNotContains(own_page, "long-text-fold")
