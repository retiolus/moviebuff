"""Caching of the signing key a signed delivery is checked against."""

import json
from unittest.mock import patch

from django.contrib.auth import get_user_model
from django.core.cache import cache
from django.test import RequestFactory, TestCase, override_settings

from fedi.models import FediInboxActivity
from fedi.tasks import process_inbox_activity
from fedi.utils import _actor_cache_key, build_signed_headers
from fedi.views import inbox


@override_settings(
    ACTIVITYPUB_ENABLED=True,
    ACTIVITYPUB_DOMAIN="https://example.com",
    ROOT_URLCONF="moviebuff.urls",
)
class ActorKeyCacheTests(TestCase):
    def setUp(self):
        cache.clear()
        User = get_user_model()
        self.user = User.objects.create_user(username="alice", password="pwd")
        self.actor = self.user.fediactor
        # Two more local actors stand in for sending servers: each owns a real
        # key pair, so the deliveries below carry genuine signatures.
        self.sender = User.objects.create_user(username="bob", password="pwd").fediactor
        self.stranger = User.objects.create_user(username="carol", password="pwd").fediactor

    def actor_document(self, of=None):
        of = of or self.sender
        return {
            "id": self.sender.actor_id,
            "inbox": self.sender.inbox_url,
            "publicKey": {"publicKeyPem": of.public_key_pem},
        }

    def deliver(self, fetch):
        """POST an Accept to alice's inbox, signed by bob, and process it."""
        path = f"/users/{self.user.username}/inbox"
        activity = {
            "@context": "https://www.w3.org/ns/activitystreams",
            "id": f"{self.sender.actor_id}/accepts/1",
            "type": "Accept",
            "actor": self.sender.actor_id,
            "object": f"{self.actor.actor_id}/follows/1",
        }
        body = json.dumps(activity).encode()
        headers, _ = build_signed_headers(
            self.sender, f"https://example.com{path}", body
        )
        content_type = headers.pop("Content-Type")
        request = RequestFactory().post(
            path, body, content_type=content_type, headers=headers
        )
        with (
            patch("fedi.utils.fetch_actor", side_effect=fetch) as fetched,
            patch("fedi.views.process_inbox_activity.delay") as queue,
        ):
            queue.side_effect = lambda activity_id: process_inbox_activity(activity_id)
            inbox(request, self.user.username)
        return fetched

    def test_a_second_delivery_does_not_dial_the_peer_again(self):
        def fetch(actor_id):
            return self.actor_document()

        self.deliver(fetch)
        second = self.deliver(fetch)
        self.assertEqual(second.call_count, 0)
        self.assertEqual(
            list(FediInboxActivity.objects.values_list("status", flat=True)),
            [FediInboxActivity.PROCESSED, FediInboxActivity.PROCESSED],
        )

    def test_a_key_rotated_since_we_cached_it_is_fetched_again(self):
        # What the cache holds no longer verifies anything the peer sends, and
        # that reads exactly like a forgery until the current key is asked for.
        cache.set(
            _actor_cache_key(self.sender.actor_id),
            self.actor_document(of=self.stranger),
            60,
        )
        fetched = self.deliver(lambda actor_id: self.actor_document())
        self.assertEqual(fetched.call_count, 1)
        record = FediInboxActivity.objects.get()
        self.assertEqual(record.status, FediInboxActivity.PROCESSED)
        self.assertEqual(record.last_error, "")

    def test_a_signature_the_freshly_read_key_denies_is_refused_at_once(self):
        # Nothing was cached, so the key that failed is the peer's current one.
        # Asking again would only let a flood of forgeries cost two requests.
        fetched = self.deliver(lambda actor_id: self.actor_document(of=self.stranger))
        self.assertEqual(fetched.call_count, 1)
        record = FediInboxActivity.objects.get()
        self.assertEqual(record.status, FediInboxActivity.FAILED)
        self.assertEqual(record.last_error, "Bad signature")

    def test_a_forgery_survives_neither_the_cached_key_nor_the_current_one(self):
        cache.set(
            _actor_cache_key(self.sender.actor_id),
            self.actor_document(of=self.stranger),
            60,
        )
        fetched = self.deliver(lambda actor_id: self.actor_document(of=self.stranger))
        self.assertEqual(fetched.call_count, 1)
        record = FediInboxActivity.objects.get()
        self.assertEqual(record.status, FediInboxActivity.FAILED)
        self.assertEqual(record.last_error, "Bad signature")

    def test_a_peer_that_publishes_no_key_is_refused(self):
        fetched = self.deliver(lambda actor_id: {"id": self.sender.actor_id})
        self.assertEqual(fetched.call_count, 1)
        record = FediInboxActivity.objects.get()
        self.assertEqual(record.status, FediInboxActivity.FAILED)
        self.assertEqual(record.last_error, "No public key")

    def test_a_peer_that_cannot_be_reached_is_not_cached_as_unreachable(self):
        from fedi.utils import HttpSignatureError

        def unreachable(actor_id):
            raise HttpSignatureError("Refusing to fetch actor")

        self.deliver(unreachable)
        self.assertEqual(FediInboxActivity.objects.get().status, FediInboxActivity.FAILED)

        fetched = self.deliver(lambda actor_id: self.actor_document())
        self.assertEqual(fetched.call_count, 1)
        self.assertEqual(
            FediInboxActivity.objects.order_by("-id").first().status,
            FediInboxActivity.PROCESSED,
        )
