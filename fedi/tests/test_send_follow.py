"""The Follow leaves the request cycle, so the task owns delivery and retries."""

from types import SimpleNamespace
from unittest.mock import patch

from celery.exceptions import Retry
from django.contrib.auth import get_user_model
from django.test import TestCase, override_settings

from fedi.models import FediFollowing
from fedi.tasks import send_follow
from fedi.utils import HttpSignatureError

REMOTE_ID = "https://remote.example/users/charlie"


@override_settings(
    ACTIVITYPUB_ENABLED=True,
    ACTIVITYPUB_DOMAIN="https://example.com",
    ROOT_URLCONF="moviebuff.urls",
)
class SendFollowTaskTests(TestCase):
    def setUp(self):
        User = get_user_model()
        self.alice = User.objects.create_user(username="alice", password="pwd")
        self.actor = self.alice.fediactor
        self.following = FediFollowing.objects.create(
            actor=self.actor,
            remote_actor_id=REMOTE_ID,
            state=FediFollowing.PENDING,
            follow_ap_id="https://example.com/users/alice/follows/abc",
        )

    @patch("fedi.tasks.post_activity")
    @patch("fedi.tasks.fetch_actor")
    def test_it_delivers_the_recorded_follow_id(self, mock_fetch, mock_post):
        mock_fetch.return_value = {"inbox": "https://remote.example/inbox"}
        mock_post.return_value = SimpleNamespace(status_code=202)

        self.assertTrue(send_follow(self.following.id))

        target, payload = mock_post.call_args.args[1], mock_post.call_args.args[2]
        self.assertEqual(target, "https://remote.example/inbox")
        self.assertEqual(payload["type"], "Follow")
        self.assertEqual(payload["id"], self.following.follow_ap_id)
        self.assertEqual(payload["object"], REMOTE_ID)

    @patch("fedi.tasks.post_activity")
    @patch("fedi.tasks.fetch_actor")
    def test_it_prefers_the_personal_inbox_over_the_shared_one(
        self, mock_fetch, mock_post
    ):
        mock_fetch.return_value = {
            "inbox": "https://remote.example/users/charlie/inbox",
            "endpoints": {"sharedInbox": "https://remote.example/inbox"},
        }
        mock_post.return_value = SimpleNamespace(status_code=202)

        send_follow(self.following.id)

        self.assertEqual(
            mock_post.call_args.args[1], "https://remote.example/users/charlie/inbox"
        )

    @patch("fedi.tasks.fetch_actor")
    def test_it_records_why_an_unreachable_server_failed(self, mock_fetch):
        mock_fetch.side_effect = HttpSignatureError("connection refused")

        with self.assertRaises(Retry):
            send_follow(self.following.id)

        self.following.refresh_from_db()
        self.assertIn("connection refused", self.following.last_error)
        self.assertEqual(self.following.state, FediFollowing.PENDING)

    @patch("fedi.tasks.post_activity")
    @patch("fedi.tasks.fetch_actor")
    def test_it_stops_when_the_request_was_withdrawn(self, mock_fetch, mock_post):
        following_id = self.following.id
        self.following.delete()

        self.assertFalse(send_follow(following_id))
        mock_post.assert_not_called()

    @patch("fedi.tasks.post_activity")
    @patch("fedi.tasks.fetch_actor")
    def test_it_stops_when_the_request_was_already_accepted(self, mock_fetch, mock_post):
        self.following.state = FediFollowing.ACCEPTED
        self.following.save(update_fields=["state"])

        self.assertFalse(send_follow(self.following.id))
        mock_post.assert_not_called()
