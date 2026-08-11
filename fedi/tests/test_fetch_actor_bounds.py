"""The address of a signer comes out of a header, so fetching it is bounded."""

import socket
from unittest.mock import Mock, patch

from django.test import TestCase, override_settings

from fedi.tests.fakes import actor_response, resolving_publicly
from fedi.utils import FETCH_MAX_BYTES, HttpSignatureError, fetch_actor

PEER = "https://peer.example/users/bob"


@override_settings(ACTIVITYPUB_DOMAIN="https://example.com")
class FetchActorBoundsTests(TestCase):
    def resolving_to(self, address):
        return patch(
            "fedi.utils.socket.getaddrinfo",
            return_value=[(socket.AF_INET, None, None, "", (address, 443))],
        )

    def test_a_public_peer_is_read(self):
        with resolving_publicly(), patch("fedi.utils.requests.get") as get:
            get.return_value = actor_response({"id": PEER, "inbox": f"{PEER}/inbox"})

            self.assertEqual(fetch_actor(PEER)["inbox"], f"{PEER}/inbox")

    def test_our_own_network_is_never_dialled(self):
        with self.resolving_to("127.0.0.1"), patch("fedi.utils.requests.get") as get:
            with self.assertRaises(HttpSignatureError):
                fetch_actor(PEER)

            get.assert_not_called()

    def test_a_link_local_address_is_never_dialled(self):
        # The address a cloud host answers its own credentials on.
        with (
            self.resolving_to("169.254.169.254"),
            patch("fedi.utils.requests.get") as get,
        ):
            with self.assertRaises(HttpSignatureError):
                fetch_actor(PEER)

            get.assert_not_called()

    def test_plain_http_is_never_dialled(self):
        with resolving_publicly(), patch("fedi.utils.requests.get") as get:
            with self.assertRaises(HttpSignatureError):
                fetch_actor("http://peer.example/users/bob")

            get.assert_not_called()

    def test_a_redirect_is_not_followed(self):
        redirect = Mock()
        redirect.status_code = 302
        redirect.raise_for_status.return_value = None
        with resolving_publicly(), patch("fedi.utils.requests.get") as get:
            get.return_value = redirect

            with self.assertRaises(HttpSignatureError):
                fetch_actor(PEER)

            self.assertFalse(get.call_args.kwargs["allow_redirects"])

    def test_an_answer_that_never_ends_is_cut_off(self):
        endless = Mock()
        endless.status_code = 200
        endless.raise_for_status.return_value = None
        endless.raw.read.return_value = b"x" * (FETCH_MAX_BYTES + 1)
        with resolving_publicly(), patch("fedi.utils.requests.get") as get:
            get.return_value = endless

            with self.assertRaises(HttpSignatureError):
                fetch_actor(PEER)

    def test_an_answer_that_is_not_an_actor_is_refused(self):
        with resolving_publicly(), patch("fedi.utils.requests.get") as get:
            get.return_value = actor_response(["not", "an", "actor"])

            with self.assertRaises(HttpSignatureError):
                fetch_actor(PEER)
