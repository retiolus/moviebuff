import json
from types import SimpleNamespace
from unittest.mock import patch

from django.contrib.auth import get_user_model
from django.test import TestCase, override_settings

from fedi.models import (
    FediActivity,
    FediDelivery,
    FediFollower,
    FediInboxActivity,
)
from fedi.tasks import deliver_activity, process_inbox_activity


@override_settings(ACTIVITYPUB_DOMAIN="https://example.com")
class DeliverActivityLogTests(TestCase):
    """Outbound delivery should log start and result (ActivityPub §6.11)."""

    @classmethod
    def setUpTestData(cls):
        User = get_user_model()
        cls.user = User.objects.create_user(username="alice", password="pwd")
        profile = cls.user.userprofile
        profile.fedi_enabled = True
        profile.save()
        cls.actor = cls.user.fediactor
        cls.remote_inbox = "https://remote.example/inbox"
        cls.follower = FediFollower.objects.create(
            actor=cls.actor,
            remote_actor_id="https://remote.example/users/bob",
            inbox=cls.remote_inbox,
            state=FediFollower.ACCEPTED,
        )
        cls.activity = FediActivity.objects.create(
            actor=cls.actor,
            ap_id="https://example.com/activities/1",
            type="Create",
            payload={"type": "Create", "object": {"type": "Note", "id": "n1"}},
            visibility="public",
        )

    @patch("fedi.tasks.post_activity")
    def test_deliver_activity_logs(self, mock_post):
        mock_post.return_value = SimpleNamespace(status_code=202, text="")
        events = []
        with patch("fedi.tasks.log_evt", side_effect=lambda e, **f: events.append(e)):
            ok = deliver_activity(self.activity.id, self.follower.id)
        self.assertTrue(ok)
        delivery = FediDelivery.objects.get(activity=self.activity, follower=self.follower)
        self.assertEqual(delivery.status, FediDelivery.SENT)
        self.assertIn("delivery.start", events)
        self.assertIn("delivery.sent", events)


@override_settings(ACTIVITYPUB_DOMAIN="https://example.com")
class ProcessInboxActivityLogTests(TestCase):
    """Inbound Follow processing must log steps (ActivityPub §6.2.1)."""

    @classmethod
    def setUpTestData(cls):
        User = get_user_model()
        cls.user = User.objects.create_user(username="alice", password="pwd")
        profile = cls.user.userprofile
        profile.fedi_enabled = True
        profile.save()
        cls.actor = cls.user.fediactor
        cls.remote_actor = "https://remote.example/users/bob"
        cls.remote_inbox = "https://remote.example/inbox"
        follow = {
            "@context": "https://www.w3.org/ns/activitystreams",
            "id": "https://remote.example/follow/1",
            "type": "Follow",
            "actor": cls.remote_actor,
            "object": cls.actor.actor_id,
        }
        cls.rec = FediInboxActivity.objects.create(
            actor=cls.actor,
            body=json.dumps(follow),
            headers={},
            method="POST",
            path="/inbox",
        )

    @patch("fedi.tasks.deliver_activity.delay")
    @patch("fedi.tasks.fetch_actor")
    @patch("fedi.tasks.verify_http_signature")
    def test_process_inbox_activity_logs(self, mock_verify, mock_fetch, mock_delay):
        mock_verify.return_value = ({"id": self.remote_actor}, f"{self.remote_actor}#main-key")
        mock_fetch.return_value = {"inbox": self.remote_inbox}
        events = []
        with patch("fedi.tasks.log_evt", side_effect=lambda e, **f: events.append(e)):
            ok = process_inbox_activity(self.rec.id)
        self.assertTrue(ok)
        follower = FediFollower.objects.get(remote_actor_id=self.remote_actor)
        self.assertEqual(follower.state, FediFollower.ACCEPTED)
        self.assertIn("inbox.process.start", events)
        self.assertIn("inbox.follow.accepted", events)
