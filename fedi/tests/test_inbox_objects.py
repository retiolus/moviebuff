"""Notes only reach us by delivery once the follow holds; strangers do not."""

import json
from unittest.mock import patch

from django.contrib.auth import get_user_model
from django.core.cache import cache
from django.test import RequestFactory, TestCase, override_settings

from fedi.models import FediFollowing, FediRemoteActivity, FediRemoteActor, FediRemoteReview
from fedi.services.remote_sync import record_remote_activity
from fedi.tasks import process_inbox_activity
from fedi.tests.fakes import A_SIGNATURE
from fedi.views import inbox
from movies.models import Movie

ACTOR_ID = "https://remote.example/users/bob"
OTHER_ID = "https://remote.example/users/carol"
AP_CT = 'application/ld+json; profile="https://www.w3.org/ns/activitystreams"'


def note_activity(index, content="Watched a movie"):
    return {
        "id": f"https://remote.example/activities/{index}",
        "type": "Create",
        "actor": ACTOR_ID,
        "object": {
            "id": f"https://remote.example/notes/{index}",
            "type": "Note",
            "attributedTo": ACTOR_ID,
            "content": content,
        },
    }


ACTOR_DOC = {
    "id": ACTOR_ID,
    "type": "Person",
    "preferredUsername": "bob",
    "name": "Bobby",
    "summary": "<p>Watches movies</p>",
    "url": "https://remote.example/@bob",
    "outbox": "https://remote.example/users/bob/outbox",
    "icon": {"url": "https://remote.example/bob.png"},
}


@override_settings(
    ACTIVITYPUB_ENABLED=True,
    ACTIVITYPUB_DOMAIN="https://example.com",
    ROOT_URLCONF="moviebuff.urls",
)
class InboundActivityTests(TestCase):
    def setUp(self):
        cache.clear()
        User = get_user_model()
        self.user = User.objects.create_user(username="alice", password="pwd")
        profile = self.user.userprofile
        profile.fedi_enabled = True
        profile.save()
        self.actor = self.user.fediactor
        FediRemoteActor.objects.create(
            id=ACTOR_ID, username="bob", host="remote.example", is_moviebuff=True
        )

    def _follow(self):
        FediFollowing.objects.create(
            actor=self.actor,
            remote_actor_id=ACTOR_ID,
            state=FediFollowing.ACCEPTED,
            follow_ap_id="https://example.com/users/alice/follows/1",
        )

    def _deliver(self, activity):
        req = RequestFactory().post(
            "/users/alice/inbox",
            json.dumps(activity),
            content_type=AP_CT,
            HTTP_SIGNATURE=A_SIGNATURE,
        )
        with (
            patch("fedi.tasks.verify_http_signature") as verify,
            patch("fedi.views.process_inbox_activity.delay") as queued,
        ):
            verify.return_value = ({"id": ACTOR_ID}, f"{ACTOR_ID}#main-key")
            queued.side_effect = lambda rec_id: process_inbox_activity(rec_id)
            return inbox(req, "alice")

    def test_a_post_from_a_followed_account_is_kept(self):
        self._follow()

        resp = self._deliver(note_activity(1))

        self.assertEqual(resp.status_code, 202)
        stored = FediRemoteActivity.objects.get()
        self.assertEqual(stored.ap_id, "https://remote.example/activities/1")
        self.assertEqual(stored.remote_actor_id, ACTOR_ID)

    def test_the_same_post_twice_leaves_one_row(self):
        self._follow()

        self._deliver(note_activity(1))
        self._deliver(note_activity(1))

        self.assertEqual(FediRemoteActivity.objects.count(), 1)

    def test_a_post_from_a_stranger_is_dropped(self):
        resp = self._deliver(note_activity(1))

        self.assertEqual(resp.status_code, 202)
        self.assertEqual(FediRemoteActivity.objects.count(), 0)

    def test_an_update_replaces_the_stored_payload(self):
        self._follow()
        self._deliver(note_activity(1, content="Watched a movie"))

        edited = note_activity(1, content="Watched a movie. Actually great.")
        edited["type"] = "Update"
        self._deliver(edited)

        stored = FediRemoteActivity.objects.get()
        self.assertEqual(stored.type, "Update")
        self.assertIn("Actually great", stored.payload["object"]["content"])

    def test_a_delete_removes_the_post(self):
        self._follow()
        self._deliver(note_activity(1))

        self._deliver(
            {
                "id": "https://remote.example/activities/1/delete",
                "type": "Delete",
                "actor": ACTOR_ID,
                "object": "https://remote.example/notes/1",
            }
        )

        self.assertEqual(FediRemoteActivity.objects.count(), 0)

    def _delete(self, note_id):
        self._deliver(
            {
                "id": f"{note_id}/delete",
                "type": "Delete",
                "actor": ACTOR_ID,
                "object": note_id,
            }
        )

    def _carol(self):
        return FediRemoteActor.objects.create(
            id=OTHER_ID, username="carol", host="remote.example", is_moviebuff=True
        )

    def test_a_delete_from_an_author_nobody_follows_any_more_is_honoured(self):
        self._follow()
        self._deliver(note_activity(1))
        FediFollowing.objects.all().delete()

        self._delete("https://remote.example/notes/1")

        self.assertFalse(FediRemoteActivity.objects.exists())

    def test_a_delete_takes_down_only_its_senders_posts(self):
        self._carol()
        record_remote_activity(ACTOR_ID, note_activity(1))
        theirs = note_activity(2)
        theirs["actor"] = theirs["object"]["attributedTo"] = OTHER_ID
        record_remote_activity(OTHER_ID, theirs)

        self._delete("https://remote.example/notes/1")
        self._delete("https://remote.example/notes/2")

        self.assertEqual(
            list(FediRemoteActivity.objects.values_list("remote_actor_id", flat=True)),
            [OTHER_ID],
        )

    def test_a_delete_naming_somebody_elses_post_leaves_its_review(self):
        self._follow()
        movie = Movie.objects.create(tmdb_id=98, title="Gladiator")
        FediRemoteReview.objects.create(
            ap_id="https://remote.example/notes/2",
            remote_actor=self._carol(),
            movie=movie,
            rating=4.0,
        )

        self._delete("https://remote.example/notes/2")

        self.assertTrue(FediRemoteReview.objects.exists())

    def test_record_ignores_an_activity_without_a_note(self):
        self.assertIsNone(
            record_remote_activity(ACTOR_ID, {"id": "https://remote.example/a/1", "type": "Like"})
        )
