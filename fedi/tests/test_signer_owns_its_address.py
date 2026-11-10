"""A document fetched at one address may not answer for a different account.

The signature on an inbox POST proves only that whoever sent it held the key
published at the address in ``keyId``. Which account that address belongs to is
settled by where the document was fetched from, not by what the document says
about itself — anyone can serve a document, and a document that names somebody
else is the whole of the forgery.
"""

import json
from types import SimpleNamespace
from unittest.mock import patch

from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric import rsa
from django.contrib.auth import get_user_model
from django.test import TestCase, override_settings

from fedi.models import FediFollowing, FediInboxActivity, FediRemoteActivity, FediRemoteActor
from fedi.tasks import process_inbox_activity
from fedi.tests.fakes import actor_response, resolving_publicly
from fedi.utils import build_signed_headers

VICTIM = "https://remote.example/users/bob"
FORGER = "https://evil.example/users/mallory"


def _a_key_pair() -> tuple[str, str]:
    """Return a fresh (private PEM, public PEM) pair for the forger to sign with."""
    private = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    private_pem = private.private_bytes(
        encoding=serialization.Encoding.PEM,
        format=serialization.PrivateFormat.PKCS8,
        encryption_algorithm=serialization.NoEncryption(),
    ).decode()
    public_pem = (
        private.public_key()
        .public_bytes(
            encoding=serialization.Encoding.PEM,
            format=serialization.PublicFormat.SubjectPublicKeyInfo,
        )
        .decode()
    )
    return private_pem, public_pem


@override_settings(
    ACTIVITYPUB_ENABLED=True,
    ACTIVITYPUB_DOMAIN="https://example.com",
    ROOT_URLCONF="moviebuff.urls",
)
class ASignerOwnsItsAddressTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        User = get_user_model()
        cls.user = User.objects.create_user(username="alice", password="pwd")
        profile = cls.user.userprofile
        profile.fedi_enabled = True
        profile.save()
        cls.actor = cls.user.fediactor
        FediFollowing.objects.create(
            actor=cls.actor,
            remote_actor_id=VICTIM,
            state=FediFollowing.ACCEPTED,
            follow_ap_id="https://example.com/users/alice/follows/1",
        )
        FediRemoteActor.objects.create(id=VICTIM, username="bob", host="remote.example")
        cls.private_pem, cls.public_pem = _a_key_pair()

    def deliver(self, activity, *, served_at, claiming):
        """Sign as the account at ``served_at``, whose document claims ``claiming``."""
        url = "https://example.com/users/alice/inbox"
        body = json.dumps(activity).encode()
        signer = SimpleNamespace(actor_id=served_at, private_key_pem=self.private_pem)
        headers, _ = build_signed_headers(signer, url, body)
        rec = FediInboxActivity.objects.create(
            actor=self.actor,
            body=body.decode(),
            headers=headers,
            method="POST",
            path="/users/alice/inbox",
        )
        document = {
            "id": claiming,
            "type": "Person",
            "publicKey": {"publicKeyPem": self.public_pem},
        }
        with resolving_publicly(), patch("fedi.utils.dialling.get") as get:
            get.return_value = actor_response(document)
            process_inbox_activity(rec.id)
        return FediInboxActivity.objects.get(id=rec.id)

    def a_note_from(self, actor_id):
        return {
            "id": "https://remote.example/activities/1",
            "type": "Create",
            "actor": actor_id,
            "object": {
                "id": "https://remote.example/notes/1",
                "type": "Note",
                "attributedTo": actor_id,
                "content": "A review Bob never wrote",
            },
        }

    def test_a_document_naming_somebody_else_does_not_speak_for_them(self):
        rec = self.deliver(self.a_note_from(VICTIM), served_at=FORGER, claiming=VICTIM)

        self.assertFalse(
            FediRemoteActivity.objects.exists(),
            "a stranger's key, published at a stranger's address, spoke as Bob",
        )
        self.assertEqual(rec.status, FediInboxActivity.FAILED)

    def test_an_account_signing_at_its_own_address_is_kept(self):
        rec = self.deliver(self.a_note_from(VICTIM), served_at=VICTIM, claiming=VICTIM)

        self.assertEqual(FediRemoteActivity.objects.count(), 1)
        self.assertEqual(rec.status, FediInboxActivity.PROCESSED)
