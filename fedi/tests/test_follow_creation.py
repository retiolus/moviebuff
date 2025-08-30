import json
from unittest.mock import patch

from django.test import TestCase, RequestFactory, override_settings

from fedi.actors.services import create_following
from fedi.models import FediFollowing, FediFollower
from fedi.views import inbox


@override_settings(
    ACTIVITYPUB_ENABLED=True,
    ACTIVITYPUB_DOMAIN="https://example.com",
    ROOT_URLCONF="moviebuff.urls",
)
class FollowCreationTests(TestCase):
    def setUp(self):
        from django.contrib.auth import get_user_model

        User = get_user_model()
        self.alice = User.objects.create_user(username="alice", password="pwd")
        self.bob = User.objects.create_user(username="bob", password="pwd")
        profile = self.alice.userprofile
        profile.fedi_enabled = True
        profile.save()
        profile = self.bob.userprofile
        profile.fedi_enabled = True
        profile.save()
        self.alice_actor = self.alice.fediactor
        self.bob_actor = self.bob.fediactor

    @patch("fedi.actors.services.post_activity")
    def test_local_follow_creates_records(self, mock_post):
        create_following(self.alice_actor, self.bob_actor.actor_id)
        self.assertEqual(FediFollowing.objects.count(), 1)
        self.assertEqual(FediFollower.objects.count(), 1)
        following = FediFollowing.objects.get()
        follower = FediFollower.objects.get()
        self.assertEqual(following.state, FediFollowing.ACCEPTED)
        self.assertEqual(follower.state, FediFollower.ACCEPTED)
        mock_post.assert_not_called()

    @patch("fedi.actors.services.post_activity")
    @patch("fedi.actors.services.fetch_actor")
    def test_remote_follow_waits_accept(self, mock_fetch, mock_post):
        mock_fetch.return_value = {"inbox": "https://remote.example/inbox"}
        remote = "https://remote.example/users/charlie"
        create_following(self.alice_actor, remote)
        mock_post.assert_called_once()
        following = FediFollowing.objects.get()
        self.assertEqual(following.state, FediFollowing.PENDING)

        accept = {
            "@context": ["https://www.w3.org/ns/activitystreams"],
            "type": "Accept",
            "actor": remote,
            "object": {
                "type": "Follow",
                "actor": self.alice_actor.actor_id,
                "object": remote,
            },
        }
        rf = RequestFactory()
        req = rf.post(
            "/users/alice/inbox",
            data=json.dumps(accept),
            content_type="application/activity+json",
            HTTP_SIGNATURE="sig",
        )
        with patch("fedi.views.verify_http_signature") as mock_verify:
            mock_verify.return_value = ({"id": remote}, f"{remote}#main-key")
            resp = inbox(req, "alice")
        self.assertEqual(resp.status_code, 202)
        following.refresh_from_db()
        self.assertEqual(following.state, FediFollowing.ACCEPTED)
