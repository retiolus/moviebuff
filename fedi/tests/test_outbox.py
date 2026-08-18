from unittest.mock import patch

from django.contrib.auth import get_user_model
from django.test import TestCase, override_settings

from fedi.models import FediActivity, FediFollower


@override_settings(
    ACTIVITYPUB_ENABLED=True,
    ACTIVITYPUB_DOMAIN="https://example.com",
    ROOT_URLCONF="moviebuff.urls",
    ALLOWED_HOSTS=["example.com", "testserver"],
)
class OutboxTests(TestCase):
    def setUp(self):
        User = get_user_model()
        self.user = User.objects.create_user(username="alice", password="pwd")
        profile = self.user.userprofile
        profile.fedi_enabled = True
        profile.save()
        self.actor = self.user.fediactor
        for i in range(3):
            FediActivity.objects.create(
                actor=self.actor,
                ap_id=f"https://example.com/activities/{i}",
                type="Note",
                payload={
                    "id": f"https://example.com/activities/{i}",
                    "type": "Note",
                },
            )

    def test_outbox_collection(self):
        response = self.client.get(
            "/users/alice/outbox", HTTP_ACCEPT="application/activity+json"
        )
        self.assertEqual(response.status_code, 200)
        data = response.json()
        self.assertEqual(data["type"], "OrderedCollection")
        self.assertEqual(data["totalItems"], 3)
        self.assertEqual(
            data["first"], "https://example.com/users/alice/outbox?page=1"
        )
        self.assertEqual(
            data["last"], "https://example.com/users/alice/outbox?page=1"
        )

    def test_outbox_page(self):
        response = self.client.get(
            "/users/alice/outbox?page=1", HTTP_ACCEPT="application/activity+json"
        )
        self.assertEqual(response.status_code, 200)
        data = response.json()
        self.assertEqual(data["type"], "OrderedCollectionPage")
        self.assertEqual(len(data["orderedItems"]), 3)
        self.assertEqual(
            data["orderedItems"][0]["id"], "https://example.com/activities/2"
        )
        self.assertEqual(
            data["orderedItems"][1]["id"], "https://example.com/activities/1"
        )
        self.assertEqual(
            data["orderedItems"][2]["id"], "https://example.com/activities/0"
        )

    def test_outbox_followers_visibility(self):
        FediActivity.objects.create(
            actor=self.actor,
            ap_id="https://example.com/activities/priv",
            type="Note",
            payload={
                "id": "https://example.com/activities/priv",
                "type": "Note",
            },
            visibility="followers",
        )
        response = self.client.get(
            "/users/alice/outbox?page=1", HTTP_ACCEPT="application/activity+json"
        )
        data = response.json()
        self.assertEqual(len(data["orderedItems"]), 3)

        remote_actor_id = "https://remote.example/users/bob"
        FediFollower.objects.create(
            actor=self.actor,
            remote_actor_id=remote_actor_id,
            inbox="https://remote.example/inbox",
            state=FediFollower.ACCEPTED,
        )
        header_kwargs = {
            "HTTP_SIGNATURE": "sig",
            "HTTP_HOST": "example.com",
            "HTTP_ACCEPT": "application/activity+json",
        }
        with patch("fedi.views.verify_http_signature") as mock_verify:
            mock_verify.return_value = ({"id": remote_actor_id}, "key")
            response = self.client.get(
                "/users/alice/outbox?page=1",
                **header_kwargs,
            )
        data = response.json()
        ids = [item["id"] for item in data["orderedItems"]]
        self.assertIn("https://example.com/activities/priv", ids)
        self.assertEqual(len(data["orderedItems"]), 4)

