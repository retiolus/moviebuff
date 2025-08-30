from django.test import TestCase, override_settings
from django.urls import reverse
from unittest.mock import patch, Mock
from django.contrib.auth import get_user_model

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
    @patch("fedi.views.is_moviebuff_actor", return_value=True)
    @patch("fedi.views.fetch_actor")
    @patch("fedi.views.requests.get")
    def test_follow_remote(self, mock_get, mock_fetch, mock_mb, mock_create):
        mock_resp = Mock()
        mock_resp.status_code = 200
        mock_resp.json.return_value = {
            "links": [
                {
                    "rel": "self",
                    "type": "application/activity+json",
                    "href": self.remote_actor_id,
                }
            ]
        }
        mock_get.return_value = mock_resp
        mock_fetch.return_value = {"id": self.remote_actor_id}
        url = reverse("follow_remote", args=["remote.example", "carol"])
        resp = self.client.post(url)
        self.assertEqual(resp.status_code, 302)
        self.assertEqual(
            resp["Location"], reverse("remote_profile", args=["remote.example", "carol"])
        )
        mock_create.assert_called_once_with(self.alice_actor, self.remote_actor_id)

    @patch("fedi.views.create_following")
    @patch("fedi.views.is_moviebuff_actor", return_value=False)
    @patch("fedi.views.fetch_actor")
    @patch("fedi.views.requests.get")
    def test_follow_remote_rejects_non_moviebuff(self, mock_get, mock_fetch, mock_mb, mock_create):
        mock_resp = Mock()
        mock_resp.status_code = 200
        mock_resp.json.return_value = {
            "links": [
                {
                    "rel": "self",
                    "type": "application/activity+json",
                    "href": self.remote_actor_id,
                }
            ]
        }
        mock_get.return_value = mock_resp
        mock_fetch.return_value = {"id": self.remote_actor_id}
        url = reverse("follow_remote", args=["remote.example", "carol"])
        resp = self.client.post(url)
        self.assertEqual(resp.status_code, 400)
        mock_create.assert_not_called()
