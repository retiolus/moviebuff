from types import SimpleNamespace
from unittest.mock import patch

from django.contrib.auth import get_user_model
from django.test import TestCase, override_settings
from django.urls import reverse

from fedi.actors.services import delete_following
from fedi.models import FediFollowing, FediRemoteActor
from fedi.utils import HttpSignatureError


@override_settings(
    ACTIVITYPUB_ENABLED=True,
    ACTIVITYPUB_DOMAIN="https://example.com",
    ROOT_URLCONF="moviebuff.urls",
)
class UnfollowTests(TestCase):
    def setUp(self):
        User = get_user_model()
        self.alice = User.objects.create_user(username="alice", password="pwd")
        self.bob = User.objects.create_user(username="bob", password="pwd")
        for u in (self.alice, self.bob):
            profile = u.userprofile
            profile.fedi_enabled = True
            profile.save()
        self.alice_actor = self.alice.fediactor
        self.bob_actor = self.bob.fediactor

    def test_unfollow_button_displayed(self):
        FediFollowing.objects.create(
            actor=self.alice_actor,
            remote_actor_id=self.bob_actor.actor_id,
            state=FediFollowing.ACCEPTED,
        )
        self.client.force_login(self.alice)
        resp = self.client.get(reverse("actor", args=[self.bob.username]))
        self.assertContains(resp, "Unfollow")

    def _remote_following(self, remote_id):
        FediFollowing.objects.create(
            actor=self.alice_actor,
            remote_actor_id=remote_id,
            state=FediFollowing.ACCEPTED,
            follow_ap_id="https://example.com/follows/1",
        )
        FediRemoteActor.objects.create(
            id=remote_id,
            username="charlie",
            display_name="Charlie",
            avatar_url="",
            host="remote.example",
        )

    @patch("fedi.tasks.post_activity")
    @patch("fedi.tasks.fetch_actor")
    def test_unfollow_remote_sends_undo(self, mock_fetch, mock_post):
        mock_fetch.return_value = {"inbox": "https://remote.example/inbox"}
        mock_post.return_value = SimpleNamespace(status_code=202)
        remote_id = "https://remote.example/users/charlie"
        self._remote_following(remote_id)
        self.client.force_login(self.alice)
        with self.captureOnCommitCallbacks(execute=True):
            resp = self.client.post(
                reverse("unfollow_remote", args=["remote.example", "charlie"])
            )
        self.assertRedirects(
            resp,
            reverse("remote_profile", args=["remote.example", "charlie"]),
            fetch_redirect_response=False,
        )
        self.assertFalse(
            FediFollowing.objects.filter(
                actor=self.alice_actor, remote_actor_id=remote_id
            ).exists()
        )
        mock_post.assert_called_once()
        undo = mock_post.call_args.args[2]
        self.assertEqual(undo["type"], "Undo")
        self.assertEqual(undo["object"]["id"], "https://example.com/follows/1")

    @patch("fedi.tasks.post_activity")
    @patch("fedi.tasks.fetch_actor")
    def test_unfollow_remote_drops_record_before_delivery(self, mock_fetch, mock_post):
        """An unreachable server must not keep a member subscribed."""
        mock_fetch.side_effect = HttpSignatureError("unreachable")
        remote_id = "https://remote.example/users/charlie"
        self._remote_following(remote_id)
        with self.captureOnCommitCallbacks(execute=True):
            delete_following(self.alice_actor, remote_id)
        self.assertFalse(
            FediFollowing.objects.filter(
                actor=self.alice_actor, remote_actor_id=remote_id
            ).exists()
        )
        mock_post.assert_not_called()
