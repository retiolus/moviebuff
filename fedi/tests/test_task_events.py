import json
from types import SimpleNamespace
from unittest.mock import patch

from django.test import TestCase, override_settings
import django
from django.core.management import call_command

django.setup()
call_command("migrate", run_syncdb=True, verbosity=0)

from django.contrib.auth import get_user_model
from fedi.tasks import deliver_activity, process_inbox_activity
from fedi.models import (
    FediActivity,
    FediFollower,
    FediDelivery,
    FediInboxActivity,
)


@override_settings(ACTIVITYPUB_DOMAIN="https://example.com")
class DeliverActivityLogTests(TestCase):
    """Outbound delivery should log start and result (ActivityPub §6.11)."""

    def setUp(self):
        User = get_user_model()
        self.user = User.objects.create_user(username="alice", password="pwd")
        profile = self.user.userprofile
        profile.fedi_enabled = True
        profile.save()
        self.actor = self.user.fediactor
        self.remote_inbox = "https://remote.example/inbox"
        self.follower = FediFollower.objects.create(
            actor=self.actor,
            remote_actor_id="https://remote.example/users/bob",
            inbox=self.remote_inbox,
            state=FediFollower.ACCEPTED,
        )
        self.activity = FediActivity.objects.create(
            actor=self.actor,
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

    def setUp(self):
        User = get_user_model()
        self.user = User.objects.create_user(username="alice", password="pwd")
        profile = self.user.userprofile
        profile.fedi_enabled = True
        profile.save()
        self.actor = self.user.fediactor
        self.remote_actor = "https://remote.example/users/bob"
        self.remote_inbox = "https://remote.example/inbox"
        follow = {
            "@context": "https://www.w3.org/ns/activitystreams",
            "id": "https://remote.example/follow/1",
            "type": "Follow",
            "actor": self.remote_actor,
            "object": self.actor.actor_id,
        }
        self.rec = FediInboxActivity.objects.create(
            actor=self.actor,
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
