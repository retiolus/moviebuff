import json
from unittest.mock import patch

from django.contrib.auth import get_user_model
from django.test import RequestFactory, TestCase, override_settings

from fedi.models import FediFollowing, FediInboxActivity, FediRemoteKey
from fedi.tasks import process_inbox_activity
from fedi.utils import build_signed_headers
from fedi.views import inbox


@override_settings(
    ACTIVITYPUB_ENABLED=True,
    ACTIVITYPUB_DOMAIN="https://example.com",
    ROOT_URLCONF="moviebuff.urls",
)
class InboxSignatureTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        User = get_user_model()
        cls.user = User.objects.create_user(username="alice", password="pwd")
        cls.actor = cls.user.fediactor
        # A second local actor stands in for the sending server: it owns a real
        # key pair, so the deliveries below carry a genuine signature.
        cls.sender = User.objects.create_user(username="bob", password="pwd").fediactor

    def _accept(self):
        return {
            "@context": "https://www.w3.org/ns/activitystreams",
            "id": f"{self.sender.actor_id}/accepts/1",
            "type": "Accept",
            "actor": self.sender.actor_id,
            "object": f"{self.actor.actor_id}/follows/1",
        }

    def _deliver(self, activity, sent_body=None):
        """POST ``activity`` to alice's inbox, signed by bob, and process it."""
        path = f"/users/{self.user.username}/inbox"
        signed_body = json.dumps(activity).encode()
        headers, _ = build_signed_headers(self.sender, f"https://example.com{path}", signed_body)
        content_type = headers.pop("Content-Type")
        request = RequestFactory().post(
            path,
            signed_body if sent_body is None else sent_body,
            content_type=content_type,
            headers=headers,
        )
        remote_actor = {
            "id": self.sender.actor_id,
            "inbox": self.sender.inbox_url,
            "publicKey": {"publicKeyPem": self.sender.public_key_pem},
        }
        with (
            patch("fedi.utils.fetch_actor", return_value=remote_actor),
            patch("fedi.views.process_inbox_activity.delay") as queue,
        ):
            queue.side_effect = lambda activity_id: process_inbox_activity(activity_id)
            return inbox(request, self.user.username)

    def test_inbox_verifies_signature_over_stored_headers(self):
        following = FediFollowing.objects.create(
            actor=self.actor,
            remote_actor_id=self.sender.actor_id,
            state=FediFollowing.PENDING,
            follow_ap_id=f"{self.actor.actor_id}/follows/1",
        )

        response = self._deliver(self._accept())

        self.assertEqual(response.status_code, 202)
        record = FediInboxActivity.objects.get()
        self.assertEqual(record.last_error, "")
        self.assertEqual(record.status, FediInboxActivity.PROCESSED)
        following.refresh_from_db()
        self.assertEqual(following.state, FediFollowing.ACCEPTED)

    def test_inbox_rejects_body_replaced_after_signing(self):
        following = FediFollowing.objects.create(
            actor=self.actor,
            remote_actor_id=self.sender.actor_id,
            state=FediFollowing.PENDING,
            follow_ap_id=f"{self.actor.actor_id}/follows/1",
        )
        forged = dict(self._accept(), id=f"{self.sender.actor_id}/accepts/2")

        self._deliver(self._accept(), sent_body=json.dumps(forged).encode())

        record = FediInboxActivity.objects.get()
        self.assertEqual(record.status, FediInboxActivity.FAILED)
        self.assertEqual(record.last_error, "Bad digest")
        # What nobody vouches for is not kept.
        self.assertEqual(record.body, "")
        following.refresh_from_db()
        self.assertEqual(following.state, FediFollowing.PENDING)
        self.assertFalse(FediRemoteKey.objects.exists())

    def test_a_delivery_that_verifies_teaches_us_the_key_it_was_signed_with(self):
        self._deliver(self._accept())

        key = FediRemoteKey.objects.get()
        self.assertEqual(key.key_id, f"{self.sender.actor_id}#main-key")
        self.assertEqual(key.owner, self.sender.actor_id)
        self.assertEqual(key.public_key_pem, self.sender.public_key_pem)
