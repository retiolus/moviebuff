"""Mint the key pair a server needs before it can push anything."""

import base64

from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric import ec
from django.core.management.base import BaseCommand


def _b64(raw: bytes) -> str:
    """Return base64url without padding, which is how VAPID spells a key."""
    return base64.urlsafe_b64encode(raw).rstrip(b"=").decode()


class Command(BaseCommand):
    help = "Print a fresh VAPID key pair for WEBPUSH_PUBLIC_KEY and WEBPUSH_PRIVATE_KEY."

    def handle(self, *args, **options):
        """Print a pair and nothing else. Never write one anywhere.

        A secret this command wrote to a file is a secret in the working tree,
        and the working tree of this project is mirrored to a public server. It
        is printed once, to whoever asked, on the machine that will hold it.
        """
        key = ec.generate_private_key(ec.SECP256R1())
        private = key.private_numbers().private_value.to_bytes(32, "big")
        public = key.public_key().public_bytes(
            serialization.Encoding.X962, serialization.PublicFormat.UncompressedPoint
        )
        self.stdout.write(f"WEBPUSH_PUBLIC_KEY={_b64(public)}")
        self.stdout.write(f"WEBPUSH_PRIVATE_KEY={_b64(private)}")
        self.stdout.write("WEBPUSH_CONTACT=mailto:you@example.com")
        self.stdout.write("")
        self.stderr.write(
            self.style.WARNING(
                "Put these in the server's environment, not in the repository. "
                "Replacing a pair that is already in use silently breaks every "
                "device already subscribed to it: each has to subscribe again."
            )
        )
