"""The wire form of the Accept and Reject that answer a Follow."""

import json
from unittest.mock import patch

from django.test import TestCase, override_settings

from fedi.models import FediActivity, FediFollower, FediInboxActivity
from fedi.tasks import process_inbox_activity
from fedi.tests.fakes import A_SIGNATURE, actor_response, resolving_publicly


@override_settings(
    ACTIVITYPUB_ENABLED=True,
    ACTIVITYPUB_DOMAIN="https://example.com",
    ROOT_URLCONF="moviebuff.urls",
)
class FollowAnswerTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        from django.contrib.auth import get_user_model

        User = get_user_model()
        cls.user = User.objects.create_user(username="alice", password="pwd")
        profile = cls.user.userprofile
        profile.fedi_enabled = True
        profile.save()
        cls.actor_id = cls.user.fediactor.actor_id
        cls.remote_actor = "https://remote.example/users/bob"

    def answer_to(self, follow, of_type="Accept"):
        """Run a Follow through the inbox and return the answer it produced."""
        record = FediInboxActivity.objects.create(
            actor=self.user.fediactor,
            body=json.dumps(follow),
            headers={"Signature": A_SIGNATURE},
            method="POST",
            path="/inbox",
        )
        with (
            resolving_publicly(),
            patch("fedi.utils.dialling.get") as mock_get,
            patch("fedi.tasks.verify_http_signature") as mock_verify,
            patch("fedi.tasks.deliver_activity.delay"),
        ):
            mock_get.return_value = actor_response(
                {"id": self.remote_actor, "type": "Person", "inbox": "https://remote.example/inbox"}
            )
            mock_verify.return_value = (
                {"id": self.remote_actor},
                f"{self.remote_actor}#main-key",
            )
            process_inbox_activity(record.id)
        return FediActivity.objects.get(type=of_type).payload

    def test_accept_quotes_the_whole_follow(self):
        # Bookwyrm deserializes `object` into a Follow and calls to_model() on
        # it; a bare id string raises there and the request is never settled.
        follow_id = "https://remote.example/user/bob#follows/1"
        payload = self.answer_to(
            {
                "type": "Follow",
                "id": follow_id,
                "actor": self.remote_actor,
                "object": self.actor_id,
            }
        )
        self.assertEqual(
            payload["object"],
            {
                "type": "Follow",
                "id": follow_id,
                "actor": self.remote_actor,
                "object": self.actor_id,
            },
        )
        self.assertEqual(FediFollower.objects.get().state, FediFollower.ACCEPTED)

    def test_accept_quotes_a_follow_that_carried_no_id(self):
        payload = self.answer_to(
            {"type": "Follow", "actor": self.remote_actor, "object": self.actor_id}
        )
        self.assertNotIn("id", payload["object"])
        self.assertEqual(payload["object"]["actor"], self.remote_actor)
        self.assertEqual(payload["object"]["object"], self.actor_id)

    def test_reject_quotes_the_whole_follow(self):
        follow_id = "https://remote.example/user/bob#follows/2"
        payload = self.answer_to(
            {
                "type": "Follow",
                "id": follow_id,
                "actor": self.remote_actor,
                # A Follow for somebody who is not the account it was sent to.
                "object": "https://example.com/users/carol",
            },
            of_type="Reject",
        )
        self.assertEqual(payload["object"]["id"], follow_id)
        self.assertEqual(payload["object"]["type"], "Follow")
        self.assertEqual(FediFollower.objects.get().state, FediFollower.BLOCKED)
