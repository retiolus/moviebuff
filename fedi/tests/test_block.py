"""A peer that blocks one of ours, and what stops going between the two."""

import json
from unittest.mock import patch

from django.contrib.auth import get_user_model
from django.test import RequestFactory, TestCase, override_settings

from fedi.actors.services import create_following
from fedi.models import FediActivity, FediBlock, FediFollower, FediFollowing
from fedi.services.blocks import kept_apart, lift_block, record_block
from fedi.tasks import process_inbox_activity
from fedi.tests.fakes import A_SIGNATURE
from fedi.views import inbox

BOB = "https://remote.example/users/bob"
AP_CT = 'application/ld+json; profile="https://www.w3.org/ns/activitystreams"'


@override_settings(
    ACTIVITYPUB_ENABLED=True,
    ACTIVITYPUB_DOMAIN="https://example.com",
    ROOT_URLCONF="moviebuff.urls",
)
class BlockTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        cls.user = get_user_model().objects.create_user(username="alice", password="pwd")
        profile = cls.user.userprofile
        profile.fedi_enabled = True
        profile.save()
        cls.actor = cls.user.fediactor

    def both_ways(self):
        FediFollower.objects.create(
            actor=self.actor,
            remote_actor_id=BOB,
            inbox=f"{BOB}/inbox",
            state=FediFollower.ACCEPTED,
        )
        FediFollowing.objects.create(
            actor=self.actor, remote_actor_id=BOB, state=FediFollowing.ACCEPTED
        )

    def deliver(self, activity):
        request = RequestFactory().post(
            "/users/alice/inbox",
            json.dumps(activity),
            content_type=AP_CT,
            HTTP_SIGNATURE=A_SIGNATURE,
        )
        with (
            patch("fedi.tasks.verify_http_signature") as verify,
            patch("fedi.views.process_inbox_activity.delay") as queued,
        ):
            verify.return_value = ({"id": BOB}, f"{BOB}#main-key")
            queued.side_effect = lambda rec_id: process_inbox_activity(rec_id)
            return inbox(request, "alice")

    def test_a_block_severs_the_relationship_in_both_directions(self):
        self.both_ways()

        response = self.deliver(
            {"id": f"{BOB}/blocks/1", "type": "Block", "actor": BOB, "object": self.actor.actor_id}
        )

        self.assertEqual(response.status_code, 202)
        self.assertFalse(FediFollower.objects.exists())
        self.assertFalse(FediFollowing.objects.exists())
        self.assertTrue(kept_apart(self.actor, BOB))

    def test_a_block_is_never_answered(self):
        self.deliver(
            {"id": f"{BOB}/blocks/1", "type": "Block", "actor": BOB, "object": self.actor.actor_id}
        )

        # A Block is a statement, not a request: an Accept back would be
        # answering something nobody asked.
        self.assertFalse(FediActivity.objects.filter(type="Accept").exists())

    def test_the_same_block_twice_leaves_one_row(self):
        record_block(self.actor, BOB)
        record_block(self.actor, BOB)

        self.assertEqual(FediBlock.objects.count(), 1)

    def test_a_member_cannot_follow_an_account_that_blocked_them(self):
        record_block(self.actor, BOB)

        sent = create_following(self.actor, BOB)

        # Their server has already said it will carry nothing between the two,
        # so a Follow would sit pending against an answer never coming.
        self.assertIsNone(sent)
        self.assertFalse(FediFollowing.objects.exists())

    def test_taking_the_block_back_lets_a_follow_through_again(self):
        record_block(self.actor, BOB)

        response = self.deliver(
            {
                "id": f"{BOB}/undo/1",
                "type": "Undo",
                "actor": BOB,
                "object": {
                    "id": f"{BOB}/blocks/1",
                    "type": "Block",
                    "actor": BOB,
                    "object": self.actor.actor_id,
                },
            }
        )

        self.assertEqual(response.status_code, 202)
        self.assertFalse(kept_apart(self.actor, BOB))
        with (
            patch("django.db.transaction.on_commit", lambda f: f()),
            patch("fedi.tasks.send_follow.delay"),
        ):
            self.assertIsNotNone(create_following(self.actor, BOB))

    def test_lifting_a_block_does_not_restore_what_it_severed(self):
        self.both_ways()
        record_block(self.actor, BOB)

        lift_block(self.actor, BOB)

        self.assertFalse(FediFollower.objects.exists())
        self.assertFalse(FediFollowing.objects.exists())

    def test_a_block_naming_nobody_is_no_block(self):
        self.assertFalse(record_block(self.actor, ""))
        self.assertFalse(kept_apart(self.actor, ""))
