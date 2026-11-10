"""Likes and boosts a peer puts on a local note."""

import json
from unittest.mock import patch

from django.contrib.auth import get_user_model
from django.test import RequestFactory, TestCase, override_settings

from fedi.models import FediActivity, FediInboxActivity, FediLike, FediShare
from fedi.tasks import process_inbox_activity
from fedi.tests.fakes import A_SIGNATURE

NOTE_UUID = "a802a9c8-5b26-4b5f-bd4c-326be0a42a02"
NOTE_ID = f"https://example.com/notes/{NOTE_UUID}"


@override_settings(
    ACTIVITYPUB_ENABLED=True,
    ACTIVITYPUB_DOMAIN="https://example.com",
    ROOT_URLCONF="moviebuff.urls",
)
class PeerReactionTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        User = get_user_model()
        cls.user = User.objects.create_user(username="alice", password="pwd")
        cls.actor = cls.user.fediactor
        cls.remote_actor = "https://remote.example/users/bob"
        FediActivity.objects.create(
            actor=cls.actor,
            ap_id="https://example.com/activities/1b0a9c8d-7e6f-4a5b-8c9d-0e1f2a3b4c5d",
            type="Create",
            payload={"type": "Create", "object": {"id": NOTE_ID, "type": "Note"}},
        )

    def process(self, activity, signer=None):
        """Run an activity through the inbox as a verified delivery."""
        record = FediInboxActivity.objects.create(
            actor=self.actor,
            body=json.dumps(activity),
            headers={"Signature": A_SIGNATURE},
            method="POST",
            path="/inbox",
        )
        signer = signer or activity.get("actor")
        with patch("fedi.tasks.verify_http_signature") as verify:
            verify.return_value = ({"id": signer}, f"{signer}#main-key")
            process_inbox_activity(record.id)
        record.refresh_from_db()
        return record

    def like(self, ap_id=f"{'https://remote.example/users/bob'}#likes/1"):
        return {
            "@context": "https://www.w3.org/ns/activitystreams",
            "id": ap_id,
            "type": "Like",
            "actor": self.remote_actor,
            "object": NOTE_ID,
        }

    def announce(self):
        return {
            "@context": "https://www.w3.org/ns/activitystreams",
            "id": "https://remote.example/users/bob/statuses/1/activity",
            "type": "Announce",
            "actor": self.remote_actor,
            "to": ["https://www.w3.org/ns/activitystreams#Public"],
            "object": NOTE_ID,
        }

    def test_a_like_on_a_local_note_is_kept(self):
        record = self.process(self.like())
        self.assertEqual(record.status, FediInboxActivity.PROCESSED)
        like = FediLike.objects.get()
        self.assertEqual(like.parent_note_id, NOTE_ID)
        self.assertEqual(like.actor_id, self.remote_actor)
        self.assertEqual(like.raw["type"], "Like")

    def test_a_boost_of_a_local_note_is_kept(self):
        self.process(self.announce())
        boost = FediShare.objects.get()
        self.assertEqual(boost.parent_note_id, NOTE_ID)
        self.assertEqual(boost.actor_id, self.remote_actor)

    def test_the_same_like_twice_leaves_one_row(self):
        self.process(self.like())
        self.process(self.like())
        self.assertEqual(FediLike.objects.count(), 1)

    def test_a_like_on_a_note_this_server_does_not_serve_is_dropped(self):
        stray = dict(self.like(), object="https://elsewhere.example/notes/1")
        record = self.process(stray)
        # Acknowledged, because refusing it would only make the peer retry.
        self.assertEqual(record.status, FediInboxActivity.PROCESSED)
        self.assertEqual(FediLike.objects.count(), 0)

    def test_a_like_with_no_id_is_dropped(self):
        anonymous = self.like()
        del anonymous["id"]
        self.process(anonymous)
        self.assertEqual(FediLike.objects.count(), 0)

    def test_an_undo_takes_back_the_like_it_names(self):
        self.process(self.like())
        undo = {
            "@context": "https://www.w3.org/ns/activitystreams",
            "id": f"{self.remote_actor}#likes/1/undo",
            "type": "Undo",
            "actor": self.remote_actor,
            "object": self.like(),
        }
        record = self.process(undo)
        self.assertEqual(record.status, FediInboxActivity.PROCESSED)
        self.assertEqual(FediLike.objects.count(), 0)

    def test_an_undo_naming_only_the_id_takes_it_back_too(self):
        self.process(self.like())
        undo = {
            "@context": "https://www.w3.org/ns/activitystreams",
            "id": f"{self.remote_actor}#likes/1/undo",
            "type": "Undo",
            "actor": self.remote_actor,
            "object": f"{self.remote_actor}#likes/1",
        }
        self.process(undo)
        self.assertEqual(FediLike.objects.count(), 0)

    def test_nobody_can_take_back_somebody_elses_like(self):
        self.process(self.like())
        thief = "https://remote.example/users/mallory"
        undo = {
            "@context": "https://www.w3.org/ns/activitystreams",
            "id": f"{thief}#undo/1",
            "type": "Undo",
            "actor": thief,
            "object": self.like(),
        }
        self.process(undo, signer=thief)
        self.assertEqual(FediLike.objects.count(), 1)

    def test_the_likes_collection_publishes_what_was_kept(self):
        self.process(self.like())
        self.process(self.announce())
        from fedi.views import note_likes, note_shares

        request = RequestFactory().get(
            f"/notes/{NOTE_UUID}/likes", HTTP_ACCEPT="application/activity+json"
        )
        likes = json.loads(note_likes(request, NOTE_UUID).content)
        shares = json.loads(note_shares(request, NOTE_UUID).content)
        self.assertEqual(likes["totalItems"], 1)
        self.assertEqual(shares["totalItems"], 1)
        self.assertEqual(likes["items"][0]["actor"], self.remote_actor)
