"""The one request this server sends that it cannot sign as it sends it.

A farewell is signed while the account still has a key and posted after the
account is gone (:class:`~fedi.models.FediFarewell`), so the bytes and the
headers are read back out of a row rather than built. Touch either on the way to
the socket and the digest stops describing the body, the signature stops
describing the digest, and every peer answers ``401`` to the one activity that
cannot be sent again.

The delivery door it goes through is the writing one, so the same rules hold as
for a signed ``post_activity``: a checked address rather than a name, and no
redirect followed — "put it over there" addressed to a request this server can
no longer re-sign is a replay handed to whoever asked.
"""

import socket
from unittest.mock import Mock, patch

import requests
from django.test import TestCase, override_settings

from fedi.tests.fakes import A_PUBLIC_ADDRESS
from fedi.utils import post_as_it_was_signed

INBOX = "https://peer.example/inbox"
BODY = b'{"type": "Delete", "actor": "https://example.com/users/ana"}'
HEADERS = {
    "Host": "peer.example",
    "Date": "Mon, 01 Sep 2026 10:00:00 GMT",
    "Digest": "SHA-256=2jmj7l5rSw0yVb/vlWAYkK/YBwk=",
    "Signature": 'keyId="https://example.com/users/ana#main-key",signature="Zm9v"',
    "Content-Type": 'application/ld+json; profile="https://www.w3.org/ns/activitystreams"',
}


def _resolving(address):
    """Make every name a test dials answer with ``address``."""
    return patch(
        "fedi.utils.socket.getaddrinfo",
        return_value=[(socket.AF_INET, None, None, "", (address, 443))],
    )


@override_settings(ACTIVITYPUB_DOMAIN="https://example.com")
class PostAsItWasSignedTests(TestCase):
    def test_the_bytes_that_were_signed_are_the_bytes_that_go_out(self):
        with _resolving(A_PUBLIC_ADDRESS), patch("fedi.utils.dialling.request") as post:
            post.return_value = Mock(status_code=202)

            self.assertEqual(post_as_it_was_signed(INBOX, BODY, HEADERS).status_code, 202)

        self.assertEqual(post.call_args.kwargs["data"], BODY)
        # Whole, rather than header by header: one added here is one the sender
        # signed nothing about, and the peer checks the list it was given.
        self.assertEqual(post.call_args.kwargs["headers"], HEADERS)

    def test_it_goes_to_an_address_that_was_checked(self):
        with _resolving(A_PUBLIC_ADDRESS), patch("fedi.utils.dialling.request") as post:
            post.return_value = Mock(status_code=202)
            post_as_it_was_signed(INBOX, BODY, HEADERS)

        self.assertEqual(post.call_args.args[0], "POST")
        self.assertEqual(post.call_args.kwargs["addresses"], [A_PUBLIC_ADDRESS])

    def test_it_follows_no_redirect(self):
        with _resolving(A_PUBLIC_ADDRESS), patch("fedi.utils.dialling.request") as post:
            post.return_value = Mock(status_code=202)
            post_as_it_was_signed(INBOX, BODY, HEADERS)

        self.assertFalse(post.call_args.kwargs["allow_redirects"])

    def test_an_inbox_that_resolves_inside_this_network_is_not_posted_to(self):
        with _resolving("127.0.0.1"), patch("fedi.utils.dialling.request") as post:
            self.assertIsNone(post_as_it_was_signed(INBOX, BODY, HEADERS))

        self.assertEqual(post.call_count, 0, "the farewell went out anyway")

    def test_a_transport_failure_comes_back_as_nothing(self):
        # `deliver_farewell` reads a status off what comes back and decides
        # whether to try again. An exception thrown through it instead would be
        # the Celery worker's to catch, and the retry count would never move.
        with _resolving(A_PUBLIC_ADDRESS), patch("fedi.utils.dialling.request") as post:
            post.side_effect = requests.ConnectionError("nobody home")

            self.assertIsNone(post_as_it_was_signed(INBOX, BODY, HEADERS))
