"""A note has to say where the conversation under it lives."""

from django.contrib.auth import get_user_model
from django.test import TestCase, override_settings
from django.utils import timezone

from fedi.models import FediActivity, FediReply
from fedi.services.notes import note_collections
from fedi.utils import absolute_url

AP_ACCEPT = "application/activity+json"
NOTE_UUID = "11111111-1111-1111-1111-111111111111"
CAROL = "https://remote.example/users/carol"


@override_settings(
    ACTIVITYPUB_ENABLED=True,
    ACTIVITYPUB_DOMAIN="https://example.com",
    ROOT_URLCONF="moviebuff.urls",
    ALLOWED_HOSTS=["example.com"],
)
class NoteRepliesCollectionTests(TestCase):
    def setUp(self):
        self.user = get_user_model().objects.create_user(username="alice", password="pwd")
        profile = self.user.userprofile
        profile.fedi_enabled = True
        profile.save()
        self.note_id = absolute_url(f"/notes/{NOTE_UUID}")
        self.activity = FediActivity.objects.create(
            actor=self.user.fediactor,
            ap_id=absolute_url("/activities/22222222-2222-2222-2222-222222222222"),
            type="Create",
            payload={
                "type": "Create",
                "object": {"id": self.note_id, "type": "Note", "content": "Watched Heat."},
            },
        )

    def answer(self, ap_id, *, in_reply_to=None, deleted=False):
        return FediReply.objects.create(
            parent=self.activity,
            parent_note_id=self.note_id,
            in_reply_to=in_reply_to or self.note_id,
            ap_id=ap_id,
            author_actor_id=CAROL,
            author_username="carol",
            content_html="<p>Yes.</p>",
            published=timezone.now(),
            deleted_at=timezone.now() if deleted else None,
        )

    def get(self, path):
        return self.client.get(
            path,
            HTTP_ACCEPT=AP_ACCEPT,
            HTTP_HOST="example.com",
            HTTP_X_FORWARDED_PROTO="https",
        )

    def test_the_collection_lists_what_answers_the_note(self):
        self.answer(f"{CAROL}/notes/1")
        self.answer(f"{CAROL}/notes/2")

        data = self.get(f"/notes/{NOTE_UUID}/replies").json()

        self.assertEqual(data["type"], "Collection")
        self.assertEqual(data["id"], absolute_url(f"/notes/{NOTE_UUID}/replies"))
        self.assertEqual(data["totalItems"], 2)
        # Addresses, not the words: most of a thread was written elsewhere, and
        # serving it from here would be republishing it under our name.
        self.assertEqual(data["items"], [f"{CAROL}/notes/1", f"{CAROL}/notes/2"])

    def test_an_answer_to_an_answer_belongs_to_that_answer_not_to_the_note(self):
        first = self.answer(f"{CAROL}/notes/1")
        self.answer(f"{CAROL}/notes/2", in_reply_to=first.ap_id)

        data = self.get(f"/notes/{NOTE_UUID}/replies").json()

        self.assertEqual(data["items"], [f"{CAROL}/notes/1"])

    def test_a_withdrawn_answer_is_not_listed(self):
        self.answer(f"{CAROL}/notes/1", deleted=True)

        data = self.get(f"/notes/{NOTE_UUID}/replies").json()

        self.assertEqual(data["totalItems"], 0)

    def test_a_note_nobody_here_published_has_no_collection(self):
        response = self.get("/notes/33333333-3333-3333-3333-333333333333/replies")

        self.assertEqual(response.status_code, 404)

    def test_a_browser_is_not_served_a_collection(self):
        response = self.client.get(
            f"/notes/{NOTE_UUID}/replies", HTTP_ACCEPT="text/html", HTTP_HOST="example.com"
        )

        self.assertEqual(response.status_code, 404)

    def test_a_note_names_all_three_of_its_collections(self):
        collections = note_collections(NOTE_UUID)

        self.assertEqual(set(collections), {"likes", "shares", "replies"})
        self.assertEqual(
            collections["replies"]["id"], absolute_url(f"/notes/{NOTE_UUID}/replies")
        )
        self.assertEqual(collections["replies"]["type"], "Collection")

    def test_a_published_viewing_carries_them(self):
        from movies.models import Movie, Watched

        movie = Movie.objects.create(title="Heat", tmdb_id=949)
        watched = Watched.objects.create(
            user=self.user, movie=movie, watched_date=timezone.now()
        )
        watched.refresh_from_db()

        note = watched.activity.payload["object"]

        self.assertIn("likes", note)
        self.assertIn("shares", note)
        self.assertIn("replies", note)
        self.assertEqual(
            note["replies"]["id"],
            absolute_url(f"/notes/{watched.fedi_review_uuid}/replies"),
        )
