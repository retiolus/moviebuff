from django.test import TestCase, override_settings
from django.contrib.auth import get_user_model
from django.utils import timezone
from movies.models import Movie
from fedi.models import FediActivity, FediReply
from fedi.services.notes import NOTE_CONTEXT
from django.urls import reverse
import uuid

@override_settings(
    ACTIVITYPUB_ENABLED=True,
    ACTIVITYPUB_DOMAIN="https://example.com",
    ROOT_URLCONF="moviebuff.urls",
)
class NoteHTMLTests(TestCase):
    def setUp(self):
        User = get_user_model()
        self.user = User.objects.create_user(username="alice", password="pwd")
        profile = self.user.userprofile
        profile.fedi_enabled = True
        profile.save()
        self.actor = self.user.fediactor
        self.movie = Movie.objects.create(
            tmdb_id=1,
            title="The Movie",
            overview="Test",
            release_date="2020-01-01",
            tmdb_poster_path="https://img.example/movie.jpg",
        )
        self.activity_uuid = uuid.uuid4()
        activity_url = f"https://example.com/activities/{self.activity_uuid}"
        self.note_uuid = uuid.uuid4()
        note_id = f"https://example.com/notes/{self.note_uuid}"
        likes_url = f"https://example.com/notes/{self.note_uuid}/likes"
        shares_url = f"https://example.com/notes/{self.note_uuid}/shares"
        obj = {
            "id": note_id,
            "type": "Note",
            "attributedTo": self.actor.actor_id,
            "url": note_id,
            "to": ["https://www.w3.org/ns/activitystreams#Public"],
            "cc": [self.actor.followers_url],
            "content": "hello world",
            "likes": {"id": likes_url, "type": "Collection"},
            "shares": {"id": shares_url, "type": "Collection"},
        }
        payload = {
            "@context": ["https://www.w3.org/ns/activitystreams"],
            "id": activity_url,
            "type": "Create",
            "actor": self.actor.actor_id,
            "to": ["https://www.w3.org/ns/activitystreams#Public"],
            "cc": [self.actor.followers_url],
            "object": obj,
        }
        FediActivity.objects.create(
            actor=self.actor, ap_id=activity_url, type="Create", payload=payload
        )
        self.note_obj = obj

    def test_note_html(self):
        response = self.client.get(f"/notes/{self.note_uuid}")
        self.assertEqual(response.status_code, 200)
        self.assertIn("Accept", response["Vary"])
        # This page is the permalink: a link to it from inside it said nothing.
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

    def test_note_json(self):
        response = self.client.get(
            f"/notes/{self.note_uuid}", HTTP_ACCEPT="application/activity+json"
        )
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response["Content-Type"], "application/activity+json")
        # The stored note, plus the context it needs to stand on its own.
        self.assertJSONEqual(
            response.content, {"@context": NOTE_CONTEXT, **self.note_obj}
        )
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
        # The stored note, plus the context it needs to stand on its own.
        self.assertJSONEqual(
            response.content, {"@context": NOTE_CONTEXT, **self.note_obj}
        )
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
        response = self.client.get(
            f"/notes/{self.note_uuid}", HTTP_ACCEPT="application/ld+json"
        )
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response["Content-Type"], "text/html; charset=utf-8")

    def test_note_gone(self):
        activity = FediActivity.objects.first()
        activity.deleted_at = timezone.now()
        activity.visibility = "deleted"
        activity.save()

        response = self.client.get(f"/notes/{self.note_uuid}")
        self.assertEqual(response.status_code, 404)

        response = self.client.get(
            f"/activities/{self.activity_uuid}",
            HTTP_ACCEPT="application/activity+json",
        )
        self.assertEqual(response.status_code, 410)
