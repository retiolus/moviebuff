"""A delivery is read only once its signature binds the request, its body and its date.

The key is read where its id says it lives, and has to be its owner's: at the
actor's own address, or published apart from it by a server that names the
actor it belongs to, whose own document then carries the same key.
"""

import json
from datetime import timedelta
from email.utils import format_datetime
from unittest.mock import patch

from django.contrib.auth import get_user_model
from django.core.cache import cache
from django.test import RequestFactory, TestCase, override_settings
from django.utils import timezone

from fedi.keys import remember_key
from fedi.models import FediInboxActivity, FediRemoteKey
from fedi.tasks import process_inbox_activity
from fedi.tests.fakes import APeer
from fedi.utils import HttpSignatureError
from fedi.views import inbox

BOB = APeer("https://peer.example/users/bob")
PATH = "/users/alice/inbox"


@override_settings(
    ACTIVITYPUB_ENABLED=True,
    ACTIVITYPUB_DOMAIN="https://example.com",
    ROOT_URLCONF="moviebuff.urls",
)
class DeliverySignatureTests(TestCase):
    def setUp(self):
        cache.clear()
        self.alice = get_user_model().objects.create_user(username="alice", password="pwd")
        self.body = json.dumps(
            {
                "id": f"{BOB.actor_id}/likes/1",
                "type": "Like",
                "actor": BOB.actor_id,
                "object": "https://example.com/notes/nothing",
            }
        ).encode()

    def deliver(self, headers, *, documents=None, received_at=None, body=None):
        """Store a delivery as the inbox does, then read it as the worker does."""
        record = FediInboxActivity.objects.create(
            actor=self.alice.fediactor,
            body=(body or self.body).decode(),
            headers=headers,
            method="POST",
            path=PATH,
        )
        if received_at is not None:
            FediInboxActivity.objects.filter(pk=record.pk).update(created_at=received_at)
        served = documents or {BOB.actor_id: BOB.document()}

        def fetch(address):
            if isinstance(served[address], Exception):
                raise served[address]
            return served[address]

        with patch("fedi.utils.fetch_actor", side_effect=fetch):
            process_inbox_activity(record.id)
        record.refresh_from_db()
        return record

    def verified(self):
        """Whether the signature held: a key is learned from a delivery that verified."""
        return FediRemoteKey.objects.filter(owner=BOB.actor_id).exists()

    def test_a_delivery_signed_the_way_mastodon_signs_is_read(self):
        self.deliver(
            BOB.delivers(
                PATH,
                self.body,
                covered="(request-target) host date digest content-type",
                **{"content-type": "application/activity+json"},
            )
        )

        self.assertTrue(self.verified())

    def test_one_that_leaves_its_digest_out_is_not(self):
        record = self.deliver(BOB.delivers(PATH, self.body, covered="(request-target) host date"))

        self.assertIn("leaves", record.last_error)
        self.assertFalse(self.verified())

    def test_nor_one_that_leaves_its_date_out(self):
        self.deliver(BOB.delivers(PATH, self.body, covered="(request-target) host digest"))

        self.assertFalse(self.verified())

    def test_nor_one_made_for_another_server(self):
        record = self.deliver(BOB.delivers(PATH, self.body, host="elsewhere.example"))

        self.assertEqual(record.last_error, "Bad signature")

    def test_a_garbled_signature_fails_the_delivery_and_nothing_else(self):
        record = self.deliver(BOB.delivers(PATH, self.body, signature="not*base64"))

        self.assertEqual(record.status, FediInboxActivity.FAILED)
        self.assertEqual(record.last_error, "Invalid signature encoding")

    def test_a_delivery_that_waited_in_our_queue_was_not_late_when_it_came(self):
        sent = timezone.now() - timedelta(minutes=20)

        self.deliver(
            BOB.delivers(PATH, self.body, date=format_datetime(sent, usegmt=True)),
            received_at=sent,
        )

        self.assertTrue(self.verified())

    def test_a_key_published_apart_from_its_actor_is_read_where_it_lives(self):
        key_id = f"{BOB.actor_id}/main-key"
        stub = {"id": BOB.actor_id, "publicKey": {**BOB.document()["publicKey"], "id": key_id}}

        self.deliver(
            BOB.delivers(PATH, self.body, key_id=key_id),
            documents={key_id: stub, BOB.actor_id: BOB.document()},
        )

        self.assertTrue(self.verified())

    def test_but_not_when_the_actor_it_names_publishes_another(self):
        key_id = f"{BOB.actor_id}/main-key"
        stub = {"id": BOB.actor_id, "publicKey": {**BOB.document()["publicKey"], "id": key_id}}
        elsewhere = {**BOB.document(), "publicKey": {"id": BOB.key_id, "publicKeyPem": "another"}}

        record = self.deliver(
            BOB.delivers(PATH, self.body, key_id=key_id),
            documents={key_id: stub, BOB.actor_id: elsewhere},
        )

        self.assertIn("does not publish", record.last_error)

    def test_nor_when_it_does_not_answer_to_the_id_it_was_asked_by(self):
        key_id = f"{BOB.actor_id}/main-key"
        stub = {"id": BOB.actor_id, "publicKey": BOB.document()["publicKey"]}

        record = self.deliver(
            BOB.delivers(PATH, self.body, key_id=key_id),
            documents={key_id: stub, BOB.actor_id: BOB.document()},
        )

        self.assertIn("answers for", record.last_error)

    def test_nor_a_key_that_says_it_belongs_to_somebody_else(self):
        claimed = {
            **BOB.document(),
            "publicKey": {**BOB.document()["publicKey"], "owner": "https://peer.example/users/eve"},
        }

        record = self.deliver(BOB.delivers(PATH, self.body), documents={BOB.actor_id: claimed})

        self.assertIn("is said to belong to", record.last_error)

    @override_settings(ACTIVITYPUB_DOMAIN="https://example.com:8443")
    def test_our_host_counts_with_its_port_or_without(self):
        for host in ("example.com:8443", "example.com"):
            with self.subTest(host=host):
                FediRemoteKey.objects.all().delete()

                self.deliver(BOB.delivers(PATH, self.body, host=host))

                self.assertTrue(self.verified())

    def test_an_account_gone_from_its_server_can_still_say_goodbye(self):
        remember_key(BOB.key_id, BOB.actor_id, BOB.public_key_pem)
        farewell = json.dumps(
            {
                "id": f"{BOB.actor_id}#delete",
                "type": "Delete",
                "actor": BOB.actor_id,
                "object": BOB.actor_id,
            }
        ).encode()

        record = self.deliver(
            BOB.delivers(PATH, farewell),
            documents={BOB.actor_id: HttpSignatureError("gone", status=410)},
            body=farewell,
        )

        self.assertEqual(record.status, FediInboxActivity.PROCESSED)
        self.assertFalse(FediRemoteKey.objects.exists())

    def test_but_a_server_that_only_failed_to_answer_has_not_said_it_is_gone(self):
        remember_key(BOB.key_id, BOB.actor_id, BOB.public_key_pem)

        record = self.deliver(
            BOB.delivers(PATH, self.body),
            documents={BOB.actor_id: HttpSignatureError("down", status=503)},
        )

        self.assertEqual(record.status, FediInboxActivity.FAILED)

    def test_a_document_of_the_wrong_shape_fails_the_delivery_and_nothing_else(self):
        key = BOB.document()["publicKey"]
        for shape, said in (
            ({**BOB.document(), "id": ["not", "an", "address"]}, "No public key"),
            ({**BOB.document(), "publicKey": {**key, "owner": ["somebody"]}}, "said to belong"),
            ({**BOB.document(), "publicKey": {**key, "publicKeyPem": {"pem": 1}}}, "No public key"),
        ):
            with self.subTest(shape=shape):
                cache.clear()
                record = self.deliver(
                    BOB.delivers(PATH, self.body), documents={BOB.actor_id: shape}
                )

                self.assertEqual(record.status, FediInboxActivity.FAILED)
                self.assertIn(said, record.last_error)

    def test_a_key_that_names_its_owner_by_document_is_read(self):
        key = {**BOB.document()["publicKey"], "owner": {"id": BOB.actor_id}}

        self.deliver(
            BOB.delivers(PATH, self.body),
            documents={BOB.actor_id: {**BOB.document(), "publicKey": key}},
        )

        self.assertTrue(self.verified())

    def test_a_signature_this_server_cannot_read_is_turned_away_at_the_door(self):
        request = RequestFactory().post(
            PATH,
            self.body,
            content_type="application/activity+json",
            headers={"Signature-Input": 'wp=("@method");keyid="x"', "Signature": "wp=:AAAA:"},
        )

        response = inbox(request, "alice")

        self.assertEqual(response.status_code, 401)
        self.assertFalse(FediInboxActivity.objects.exists())
