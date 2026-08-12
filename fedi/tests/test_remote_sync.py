"""Following an account has to bring its history with it, not just what is next."""

import json
from unittest.mock import patch

from django.contrib.auth import get_user_model
from django.test import RequestFactory, TestCase, override_settings
from django.utils import timezone

from fedi.models import FediFollowing, FediRemoteActivity, FediRemoteActor
from fedi.services.remote_sync import sync_is_due, sync_remote_actor
from fedi.tasks import process_inbox_activity
from fedi.views import inbox

ACTOR_ID = "https://remote.example/users/bob"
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
class OutboxBackfillTests(TestCase):
    def _sync(self, items, *, moviebuff=True, actor=None):
        with patch(
            "fedi.services.remote_sync.fetch_actor", return_value=actor or ACTOR_DOC
        ), patch(
            "fedi.services.remote_sync.is_moviebuff_actor", return_value=moviebuff
        ), patch(
            "fedi.services.remote_sync.collection_items", return_value=items
        ) as walk:
            result = sync_remote_actor(ACTOR_ID)
        return result, walk

    def test_it_stores_the_notes_it_finds(self):
        result, _ = self._sync([note_activity(1), note_activity(2)])

        self.assertEqual(result["stored"], 2)
        self.assertEqual(FediRemoteActivity.objects.count(), 2)
        remote_actor = FediRemoteActor.objects.get(id=ACTOR_ID)
        self.assertEqual(remote_actor.display_name, "Bobby")
        self.assertEqual(remote_actor.avatar_url, "https://remote.example/bob.png")
        self.assertIn("Watches movies", remote_actor.summary)
        self.assertTrue(remote_actor.is_moviebuff)
        self.assertIsNotNone(remote_actor.last_synced_at)

    def test_running_it_twice_does_not_duplicate(self):
        self._sync([note_activity(1)])
        result, _ = self._sync([note_activity(1)])

        self.assertEqual(result["stored"], 0)
        self.assertEqual(FediRemoteActivity.objects.count(), 1)

    def test_it_leaves_another_server_alone(self):
        result, walk = self._sync([note_activity(1)], moviebuff=False)

        walk.assert_not_called()
        self.assertFalse(result["read_outbox"])
        self.assertEqual(FediRemoteActivity.objects.count(), 0)
        # The profile is still worth keeping.
        self.assertTrue(FediRemoteActor.objects.filter(id=ACTOR_ID).exists())

    def test_it_refuses_a_note_attributed_to_another_host(self):
        smuggled = note_activity(1)
        smuggled["id"] = "https://elsewhere.example/activities/1"
        result, _ = self._sync([smuggled])

        self.assertEqual(result["stored"], 0)
        self.assertEqual(FediRemoteActivity.objects.count(), 0)

    def test_it_skips_entries_that_are_not_notes(self):
        result, _ = self._sync(
            [
                {"id": "https://remote.example/activities/9", "type": "Like"},
                "https://remote.example/activities/10",
                note_activity(3),
            ]
        )
        self.assertEqual(result["stored"], 1)

    def test_it_survives_an_unreachable_actor(self):
        with patch(
            "fedi.services.remote_sync.fetch_actor", side_effect=OSError("boom")
        ):
            result = sync_remote_actor(ACTOR_ID)
        self.assertEqual(result["stored"], 0)
        self.assertFalse(FediRemoteActor.objects.exists())


@override_settings(
    ACTIVITYPUB_ENABLED=True,
    ACTIVITYPUB_DOMAIN="https://example.com",
    ROOT_URLCONF="moviebuff.urls",
)
class SyncScheduleTests(TestCase):
    def test_a_never_synced_moviebuff_actor_is_due(self):
        actor = FediRemoteActor.objects.create(
            id=ACTOR_ID, username="bob", host="remote.example", is_moviebuff=True
        )
        self.assertTrue(sync_is_due(actor))

    def test_a_freshly_synced_actor_is_not(self):
        actor = FediRemoteActor.objects.create(
            id=ACTOR_ID,
            username="bob",
            host="remote.example",
            is_moviebuff=True,
            last_synced_at=timezone.now(),
        )
        self.assertFalse(sync_is_due(actor))

    def test_another_servers_account_is_due_too(self):
        # Its posts are out of reach, but its name and its avatar are ours to
        # keep current, and nothing else on the site does it.
        actor = FediRemoteActor.objects.create(
            id=ACTOR_ID, username="bob", host="remote.example", is_moviebuff=False
        )
        self.assertTrue(sync_is_due(actor))

    def test_refreshing_an_account_with_no_outbox_to_read_still_counts(self):
        # Otherwise the clock never starts, and every page view asks for the
        # same refresh again.
        FediRemoteActor.objects.create(
            id=ACTOR_ID, username="bob", host="remote.example"
        )
        with patch(
            "fedi.services.remote_sync.fetch_actor",
            return_value={"id": ACTOR_ID, "preferredUsername": "bob"},
        ):
            sync_remote_actor(ACTOR_ID)
        actor = FediRemoteActor.objects.get(id=ACTOR_ID)
        self.assertIsNotNone(actor.last_synced_at)
        self.assertFalse(sync_is_due(actor))


@override_settings(
    ACTIVITYPUB_ENABLED=True,
    ACTIVITYPUB_DOMAIN="https://example.com",
    ROOT_URLCONF="moviebuff.urls",
)
class AcceptBackfillTests(TestCase):
    def setUp(self):
        User = get_user_model()
        self.user = User.objects.create_user(username="alice", password="pwd")
        profile = self.user.userprofile
        profile.fedi_enabled = True
        profile.save()
        self.actor = self.user.fediactor

    def _deliver(self, activity):
        req = RequestFactory().post(
            "/users/alice/inbox",
            json.dumps(activity),
            content_type=AP_CT,
            HTTP_SIGNATURE="sig",
        )
        with patch("fedi.tasks.verify_http_signature") as verify, patch(
            "fedi.views.process_inbox_activity.delay"
        ) as queued:
            verify.return_value = ({"id": ACTOR_ID}, f"{ACTOR_ID}#main-key")
            queued.side_effect = lambda rec_id: process_inbox_activity(rec_id)
            return inbox(req, "alice")

    def test_an_accept_triggers_the_backfill(self):
        FediFollowing.objects.create(
            actor=self.actor,
            remote_actor_id=ACTOR_ID,
            state=FediFollowing.PENDING,
            follow_ap_id="https://example.com/users/alice/follows/1",
        )

        with patch("fedi.tasks.sync_remote_actor_task.delay") as queued:
            self._deliver(
                {
                    "id": "https://remote.example/accepts/1",
                    "type": "Accept",
                    "actor": ACTOR_ID,
                    "object": "https://example.com/users/alice/follows/1",
                }
            )

        queued.assert_called_once_with(ACTOR_ID)
