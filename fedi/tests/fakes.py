"""Stand-ins for what a peer answers, so no test reaches the network.

`fetch_actor` checks the address it is about to dial and reads the answer as a
bounded stream, so a mock that only knows how to `.json()` is not enough.
"""

import base64
import hashlib
import json
import socket
from email.utils import formatdate
from functools import cache
from unittest.mock import Mock, patch

from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import padding, rsa

# Any address that is neither private nor loopback will do.
A_PUBLIC_ADDRESS = "93.184.216.34"

# What a delivery carries when the test stands in for its verification: shaped
# like a signature, since the inbox turns away one it cannot read at all.
A_SIGNATURE = 'keyId="https://remote.example/users/bob#main-key",signature="c2ln"'


def actor_response(document):
    """Return a response shaped the way `fetch_actor` reads one."""
    response = Mock()
    response.status_code = 200
    response.headers = {"Content-Type": "application/activity+json; charset=utf-8"}
    response.raise_for_status.return_value = None
    response.raw.read.return_value = json.dumps(document).encode()
    response.json.return_value = document
    return response


def a_redirect_to(location, status=301):
    """Return the answer a server gives when the thing is one door along."""
    response = Mock()
    response.status_code = status
    response.headers = {"Location": location}
    response.raise_for_status.return_value = None
    return response


def resolving_publicly():
    """Make the names a test dials look like hosts on the public internet."""
    return patch(
        "fedi.utils.socket.getaddrinfo",
        return_value=[(socket.AF_INET, None, None, "", (A_PUBLIC_ADDRESS, 443))],
    )


@cache
def _a_key():
    """Return one key pair for every peer a test invents: minting one costs time."""
    return rsa.generate_private_key(public_exponent=65537, key_size=2048)


class APeer:
    """An account on another server, holding a key of its own and signing GETs to us."""

    def __init__(self, actor_id):
        self.actor_id = actor_id
        self.key_id = f"{actor_id}#main-key"
        public = _a_key().public_key()
        self.public_key_pem = public.public_bytes(
            serialization.Encoding.PEM, serialization.PublicFormat.SubjectPublicKeyInfo
        ).decode()

    def document(self):
        """Return the actor document its server serves, key included."""
        return {
            "id": self.actor_id,
            "type": "Person",
            "inbox": f"{self.actor_id}/inbox",
            "publicKey": {
                "id": self.key_id,
                "owner": self.actor_id,
                "publicKeyPem": self.public_key_pem,
            },
        }

    def signs(self, target, *, covered="(request-target) host date", host="example.com", **sent):
        """Return what a GET to ``target`` carries, signed over ``covered``.

        ``sent`` overrides a header as sent — a stale ``date``, say — and
        ``signature`` replaces the signature itself.
        """
        values = {"host": host, "date": formatdate(usegmt=True), **sent}
        return {
            "HTTP_ACCEPT": "application/activity+json",
            "HTTP_DATE": values["date"],
            "HTTP_SIGNATURE": self._signature(f"get {target}", covered, values),
        }

    def delivers(
        self, path, body, *, covered="(request-target) host date digest", key_id=None, **sent
    ):
        """Return the headers a delivery of ``body`` to ``path`` carries, signed as asked."""
        digest = "SHA-256=" + base64.b64encode(hashlib.sha256(body).digest()).decode()
        values = {"host": "example.com", "date": formatdate(usegmt=True), "digest": digest, **sent}
        return {
            "Host": values["host"],
            "Date": values["date"],
            "Digest": digest,
            "Content-Type": "application/activity+json",
            "Signature": self._signature(f"post {path}", covered, values, key_id=key_id),
        }

    def _signature(self, request_target, covered, values, *, key_id=None):
        """Return the ``Signature`` header over ``covered``, or the one ``values`` stands in."""
        lines = [
            f"{name}: {request_target if name == '(request-target)' else values[name]}"
            for name in covered.split()
        ]
        signature = (
            values.get("signature")
            or base64.b64encode(
                _a_key().sign("\n".join(lines).encode(), padding.PKCS1v15(), hashes.SHA256())
            ).decode()
        )
        return (
            f'keyId="{key_id or self.key_id}",algorithm="rsa-sha256",'
            f'headers="{covered}",signature="{signature}"'
        )
