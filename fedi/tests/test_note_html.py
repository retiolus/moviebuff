import uuid

from django.contrib.auth import get_user_model
from django.test import TestCase, override_settings
from django.utils import timezone

from fedi.models import FediActivity, FediReply
from fedi.utils import AP_CONTEXT
from movies.models import Movie


@override_settings(
    ACTIVITYPUB_ENABLED=True,
    ACTIVITYPUB_DOMAIN="https://example.com",
    ROOT_URLCONF="moviebuff.urls",
)
class NoteHTMLTests(TestCase):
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
        cls.activity_uuid = uuid.uuid4()
        activity_url = f"https://example.com/activities/{cls.activity_uuid}"
        cls.note_uuid = uuid.uuid4()
        note_id = f"https://example.com/notes/{cls.note_uuid}"
        likes_url = f"https://example.com/notes/{cls.note_uuid}/likes"
        shares_url = f"https://example.com/notes/{cls.note_uuid}/shares"
        obj = {
            "id": note_id,
            "type": "Note",
            "attributedTo": cls.actor.actor_id,
            "url": note_id,
            "to": ["https://www.w3.org/ns/activitystreams#Public"],
            "cc": [cls.actor.followers_url],
            "content": "hello world",
            "likes": {"id": likes_url, "type": "Collection"},
            "shares": {"id": shares_url, "type": "Collection"},
        }
        payload = {
            "@context": ["https://www.w3.org/ns/activitystreams"],
            "id": activity_url,
            "type": "Create",
            "actor": cls.actor.actor_id,
            "to": ["https://www.w3.org/ns/activitystreams#Public"],
            "cc": [cls.actor.followers_url],
            "object": obj,
        }
        FediActivity.objects.create(
            actor=cls.actor, ap_id=activity_url, type="Create", payload=payload
        )
        cls.note_obj = obj

    def test_note_html(self):
        response = self.client.get(f"/notes/{self.note_uuid}")
        self.assertEqual(response.status_code, 200)
        self.assertIn("Accept", response["Vary"])
        self.assertNotContains(response, "Permalink")
        self.assertContains(response, "hello world")
        self.assertContains(
            response,
            f'<link rel="alternate" type="application/activity+json" href="https://example.com/notes/{self.note_uuid}">',
            html=True,
        )
        self.assertContains(response, f'href="https://example.com/notes/{self.note_uuid}"')
        self.assertContains(response, "0 replies")

    def test_note_html_with_replies(self):
        note_id = f"https://example.com/notes/{self.note_uuid}"
        FediReply.objects.create(
            parent_note_id=note_id,
            ap_id="https://remote/notes/1",
            author_actor_id="https://remote/users/bob",
            author_display_name="Bob",
            content_html="<p>hi</p>",
            published=timezone.now(),
        )
        response = self.client.get(f"/notes/{self.note_uuid}")
        self.assertContains(response, "1 reply")
        self.assertContains(response, "Bob")
        self.assertContains(response, "hi", html=True)

    def served_note(self):
        """The note as stored, naming its collections the way they are served now."""
        note_id = self.note_obj["id"]
        return {
            "@context": AP_CONTEXT,
            **self.note_obj,
            "likes": {"id": f"{note_id}/likes", "type": "Collection", "totalItems": 0},
            "shares": {"id": f"{note_id}/shares", "type": "Collection", "totalItems": 0},
            "replies": {
                "id": f"{note_id}/replies",
                "type": "Collection",
                "first": f"{note_id}/replies?page=1",
            },
        }

    def test_note_json(self):
        response = self.client.get(
            f"/notes/{self.note_uuid}", HTTP_ACCEPT="application/activity+json"
        )
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response["Content-Type"], "application/activity+json")
        self.assertJSONEqual(response.content, self.served_note())
        self.assertIn("Accept", response["Vary"])

    def test_note_likes_collection(self):
        response = self.client.get(
            f"/notes/{self.note_uuid}/likes",
            HTTP_ACCEPT="application/activity+json",
        )
        self.assertEqual(response.status_code, 200)
        expected = {
            "@context": ["https://www.w3.org/ns/activitystreams"],
            "id": f"https://example.com/notes/{self.note_uuid}/likes",
            "type": "Collection",
            "totalItems": 0,
            "items": [],
        }
        self.assertJSONEqual(response.content, expected)
        self.assertIn("Accept", response["Vary"])

    def test_note_shares_collection(self):
        response = self.client.get(
            f"/notes/{self.note_uuid}/shares",
            HTTP_ACCEPT="application/activity+json",
        )
        self.assertEqual(response.status_code, 200)
        expected = {
            "@context": ["https://www.w3.org/ns/activitystreams"],
            "id": f"https://example.com/notes/{self.note_uuid}/shares",
            "type": "Collection",
            "totalItems": 0,
            "items": [],
        }
        self.assertJSONEqual(response.content, expected)
        self.assertIn("Accept", response["Vary"])

    def test_note_ld_json(self):
        response = self.client.get(
            f"/notes/{self.note_uuid}",
            HTTP_ACCEPT='application/ld+json; profile="https://www.w3.org/ns/activitystreams"',
        )
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response["Content-Type"], "application/activity+json")
        self.assertJSONEqual(response.content, self.served_note())
        self.assertIn("Accept", response["Vary"])

    def test_a_dereferenced_note_declares_its_own_extensions(self):
        # Mastodon drops a body whose context does not name ActivityStreams, and
        # `rating`, `review` and `movie` mean nothing to anyone undeclared.
        response = self.client.get(
            f"/notes/{self.note_uuid}", HTTP_ACCEPT="application/activity+json"
        )

        context = response.json()["@context"]
        self.assertIn("https://www.w3.org/ns/activitystreams", context)
        terms = next(part for part in context if isinstance(part, dict))
        for term in ("movie", "rating", "review"):
            self.assertIn(term, terms)

    def test_note_ld_json_without_profile(self):
        response = self.client.get(f"/notes/{self.note_uuid}", HTTP_ACCEPT="application/ld+json")
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response["Content-Type"], "text/html; charset=utf-8")

    def test_note_gone(self):
        activity = FediActivity.objects.first()
        activity.deleted_at = timezone.now()
        activity.save()

        response = self.client.get(f"/notes/{self.note_uuid}")
        self.assertEqual(response.status_code, 404)

        response = self.client.get(
            f"/activities/{self.activity_uuid}",
            HTTP_ACCEPT="application/activity+json",
        )
        self.assertEqual(response.status_code, 410)
