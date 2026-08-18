from unittest.mock import patch

from django.contrib.auth import get_user_model
from django.test import TestCase, override_settings
from django.urls import reverse


@override_settings(
    ACTIVITYPUB_ENABLED=True,
    ACTIVITYPUB_DOMAIN="https://example.com",
    ROOT_URLCONF="moviebuff.urls",
)
class FollowViewTests(TestCase):
    def setUp(self):
        User = get_user_model()
        self.alice = User.objects.create_user(username="alice", password="pwd")
        self.bob = User.objects.create_user(username="bob", password="pwd")
        for user in (self.alice, self.bob):
            profile = user.userprofile
            profile.fedi_enabled = True
            profile.save()
        self.alice_actor = self.alice.fediactor
        self.bob_actor = self.bob.fediactor
        self.client.login(username="alice", password="pwd")
        self.remote_actor_id = "https://remote.example/actors/carol"

    @patch("fedi.views.create_following")
    def test_follow_user(self, mock_create):
        url = reverse("follow_user", args=["bob"])
        resp = self.client.post(url)
        self.assertRedirects(resp, reverse("actor", args=["bob"]))
        mock_create.assert_called_once_with(self.alice_actor, self.bob_actor.actor_id)

    @patch("fedi.views.create_following")
    @patch("fedi.views.discover_actor")
    def test_follow_remote(self, mock_discover, mock_create):
        mock_discover.return_value = (
            self.remote_actor_id,
            {"id": self.remote_actor_id},
            "",
            "",
        )
        url = reverse("follow_remote", args=["remote.example", "carol"])
        resp = self.client.post(url)
        self.assertEqual(resp.status_code, 302)
        self.assertEqual(
            resp["Location"], reverse("remote_profile", args=["remote.example", "carol"])
        )
        mock_create.assert_called_once_with(self.alice_actor, self.remote_actor_id)

    @patch("fedi.views.create_following")
    @patch("fedi.views.discover_actor")
    def test_follow_remote_works_on_any_activitypub_server(
        self, mock_discover, mock_create
    ):
        """A Follow is core ActivityPub, so a Mastodon account is fair game."""
        mock_discover.return_value = (
            self.remote_actor_id,
            {"id": self.remote_actor_id, "type": "Person"},
            "",
            "",
        )
        url = reverse("follow_remote", args=["remote.example", "carol"])
        resp = self.client.post(url)
        self.assertEqual(resp.status_code, 302)
        mock_create.assert_called_once_with(self.alice_actor, self.remote_actor_id)
