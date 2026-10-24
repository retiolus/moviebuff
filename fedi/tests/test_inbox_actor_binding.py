"""A signature says who held the key, so the body may not name someone else."""

import json
from unittest.mock import patch

from django.contrib.auth import get_user_model
from django.core.cache import cache
from django.test import RequestFactory, TestCase, override_settings

from fedi.models import (
    FediFollower,
    FediFollowing,
    FediInboxActivity,
    FediRemoteActivity,
    FediRemoteActor,
)
from fedi.tasks import process_inbox_activity
from fedi.views import inbox

VICTIM = "https://remote.example/users/bob"
FORGER = "https://evil.example/users/mallory"
AP_CT = 'application/ld+json; profile="https://www.w3.org/ns/activitystreams"'


@override_settings(
    ACTIVITYPUB_ENABLED=True,
    ACTIVITYPUB_DOMAIN="https://example.com",
    ROOT_URLCONF="moviebuff.urls",
)
class InboxActorBindingTests(TestCase):
    def setUp(self):
        cache.clear()
        User = get_user_model()
        self.user = User.objects.create_user(username="alice", password="pwd")
        profile = self.user.userprofile
        profile.fedi_enabled = True
        profile.save()
        self.actor = self.user.fediactor
        # Alice follows Bob, so anything Bob says is stored — which is exactly
        # what makes speaking in his name worth something.
        FediFollowing.objects.create(
            actor=self.actor,
            remote_actor_id=VICTIM,
            state=FediFollowing.ACCEPTED,
            follow_ap_id="https://example.com/users/alice/follows/1",
        )
        # Already known, so storing what he says costs no network call.
        FediRemoteActor.objects.create(id=VICTIM, username="bob", host="remote.example")

    def deliver(self, activity, *, signed_by):
        """Post to Alice's inbox, signed by whoever `signed_by` names."""
        req = RequestFactory().post(
            "/users/alice/inbox",
            json.dumps(activity),
            content_type=AP_CT,
            HTTP_SIGNATURE=f'keyId="{signed_by}#main-key",signature="c2ln"',
        )
        with (
            patch("fedi.tasks.verify_http_signature") as verify,
            patch("fedi.views.process_inbox_activity.delay") as queued,
        ):
            verify.return_value = ({"id": signed_by}, f"{signed_by}#main-key")
            queued.side_effect = lambda rec_id: process_inbox_activity(rec_id)
            return inbox(req, "alice")

    def review_by(self, actor_id):
        # Ids on the claimed author's host, which is what a forger would write:
        # an activity whose id sits elsewhere is dropped for that reason alone.
        return {
            "id": "https://remote.example/activities/1",
            "type": "Create",
            "actor": actor_id,
            "object": {
                "id": "https://remote.example/notes/1",
                "type": "Note",
                "attributedTo": actor_id,
                "content": "A review Bob never wrote",
            },
        }

    def test_a_note_signed_by_a_stranger_in_someone_elses_name_is_refused(self):
        self.deliver(self.review_by(VICTIM), signed_by=FORGER)

        self.assertFalse(FediRemoteActivity.objects.exists())
        rec = FediInboxActivity.objects.get()
        self.assertEqual(rec.status, FediInboxActivity.FAILED)
        self.assertIn("is not the signer", rec.last_error)

    def test_the_same_note_signed_by_its_own_author_is_kept(self):
        self.deliver(self.review_by(VICTIM), signed_by=VICTIM)

        self.assertEqual(FediRemoteActivity.objects.count(), 1)
        self.assertEqual(FediInboxActivity.objects.get().status, FediInboxActivity.PROCESSED)

    def test_a_stranger_cannot_cancel_somebody_elses_follow(self):
        FediFollower.objects.create(actor=self.actor, remote_actor_id=VICTIM)

        self.deliver(
            {
                "id": "https://evil.example/activities/2",
                "type": "Undo",
                "actor": VICTIM,
                "object": {"type": "Follow", "actor": VICTIM},
            },
            signed_by=FORGER,
        )

        self.assertTrue(
            FediFollower.objects.filter(remote_actor_id=VICTIM).exists(),
            "a follower row was removed on a forged Undo",
        )

    def test_a_trailing_slash_is_not_a_different_person(self):
        self.deliver(self.review_by(VICTIM), signed_by=f"{VICTIM}/")

        self.assertEqual(FediRemoteActivity.objects.count(), 1)

    def test_an_activity_with_no_actor_at_all_is_refused(self):
        activity = self.review_by(VICTIM)
        del activity["actor"]

        self.deliver(activity, signed_by=VICTIM)

        self.assertFalse(FediRemoteActivity.objects.exists())
        self.assertEqual(FediInboxActivity.objects.get().status, FediInboxActivity.FAILED)
