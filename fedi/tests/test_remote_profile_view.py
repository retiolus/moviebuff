from django.test import TestCase, override_settings
from unittest.mock import patch, Mock
from django.urls import reverse
from fedi.models import FediRemoteActor, FediRemoteActivity

@override_settings(
    ACTIVITYPUB_ENABLED=True,
    ACTIVITYPUB_DOMAIN="https://example.com",
    ROOT_URLCONF="moviebuff.urls",
)
class RemoteProfileViewTests(TestCase):
    def setUp(self):
        self.actor_id = "https://remote.example/actors/bob"
        self.remote_actor = FediRemoteActor.objects.create(
            id=self.actor_id, username="bob", host="remote.example"
        )
        for idx, content in enumerate(["I watched this", "Added to watchlist"]):
            payload = {
                "@context": ["https://www.w3.org/ns/activitystreams"],
                "id": f"https://remote.example/act/{idx}",
                "type": "Create",
                "actor": self.actor_id,
                "object": {
                    "id": f"https://remote.example/note/{idx}",
                    "type": "Note",
                    "content": content,
                },
            }
            FediRemoteActivity.objects.create(
                remote_actor=self.remote_actor,
                ap_id=payload["id"],
                type="Create",
                payload=payload,
            )

    @patch("fedi.views.fetch_actor")
    @patch("fedi.views.requests.get")
    def test_remote_profile_tabs(self, mock_get, mock_fetch):
        mock_resp = Mock()
        mock_resp.status_code = 200
        mock_resp.json.return_value = {
            "links": [
                {
                    "rel": "self",
                    "type": "application/activity+json",
                    "href": self.actor_id,
                }
            ]
        }
        mock_get.return_value = mock_resp
        mock_fetch.return_value = {
            "id": self.actor_id,
            "preferredUsername": "bob",
            "name": "Bobby",
            "icon": {"url": "https://remote.example/bob.jpg"},
        }
        url = reverse("remote_profile", args=["remote.example", "bob"])
        resp = self.client.get(url + "?tab=watched")
        self.assertContains(resp, "I watched this")
        self.assertNotContains(resp, "Added to watchlist")
        resp = self.client.get(url + "?tab=watchlist")
        self.assertContains(resp, "Added to watchlist")
        self.assertNotContains(resp, "I watched this")
        self.remote_actor.refresh_from_db()
        self.assertEqual(self.remote_actor.display_name, "Bobby")
        self.assertEqual(self.remote_actor.avatar_url, "https://remote.example/bob.jpg")
