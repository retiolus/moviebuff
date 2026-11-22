"""A domain answering "that account is kept over there" is followed to it.

A reply may hand the question to another domain (RFC7033 §3.1): split-domain setups rely on it.
"""

import json
import socket
from unittest.mock import Mock, patch

import requests
from django.test import TestCase, override_settings

from fedi.services.webfinger import ServerUnreachable, discover_actor
from fedi.tests.fakes import A_PUBLIC_ADDRESS, ServedBody, a_redirect_to
from fedi.utils import webfinger_document

ASKED = "peer.example"
DELEGATE = "social.example"
RESOURCE = f"acct:alice@{ASKED}"
DELEGATED = f"https://{DELEGATE}/.well-known/webfinger?resource={RESOURCE}"
PEER = f"https://{DELEGATE}/users/alice"

DELEGATE_ADDRESS = "93.184.216.35"


def _a_descriptor():
    """The answer a WebFinger question gets when the account is there."""
    jrd = Mock()
    jrd.status_code = 200
    jrd.headers = {}
    jrd.raw = ServedBody(
        json.dumps(
            {"links": [{"rel": "self", "type": "application/activity+json", "href": PEER}]}
        ).encode()
    )
    return jrd


def _resolving(by_host):
    """Answer each name with the address it is listed under, and no other."""

    def resolve(host, *_args, **_kwargs):
        return [(socket.AF_INET, None, None, "", (by_host[host], 443))]

    return patch("fedi.utils.socket.getaddrinfo", side_effect=resolve)


@override_settings(ACTIVITYPUB_DOMAIN="https://example.com", ACTIVITYPUB_USER_AGENT="MovieBuff")
class WebfingerDelegationTests(TestCase):
    def test_a_question_handed_to_another_domain_is_asked_there(self):
        with (
            _resolving({ASKED: A_PUBLIC_ADDRESS, DELEGATE: DELEGATE_ADDRESS}),
            patch("fedi.utils.dialling.get") as get,
        ):
            get.side_effect = [a_redirect_to(DELEGATED), _a_descriptor()]

            status, document = webfinger_document(ASKED, RESOURCE)

        self.assertEqual((status, document["links"][0]["href"]), (200, PEER))
        self.assertEqual(get.call_args_list[1].args[0], DELEGATED)

    def test_the_second_domain_is_dialled_at_its_own_addresses(self):
        # The addresses carried into the walk were checked for the first host: reusing them for
        # the second asks a machine that never claimed the name.
        with (
            _resolving({ASKED: A_PUBLIC_ADDRESS, DELEGATE: DELEGATE_ADDRESS}),
            patch("fedi.utils.dialling.get") as get,
        ):
            get.side_effect = [a_redirect_to(DELEGATED), _a_descriptor()]

            webfinger_document(ASKED, RESOURCE)

        self.assertEqual(get.call_args_list[0].args[1], [A_PUBLIC_ADDRESS])
        self.assertEqual(get.call_args_list[1].args[1], [DELEGATE_ADDRESS])

    def test_a_domain_handed_this_network_is_not_asked(self):
        with (
            _resolving({ASKED: A_PUBLIC_ADDRESS, DELEGATE: "127.0.0.1"}),
            patch("fedi.utils.dialling.get") as get,
        ):
            get.side_effect = [a_redirect_to(DELEGATED), _a_descriptor()]

            with self.assertRaises(requests.exceptions.InvalidURL):
                webfinger_document(ASKED, RESOURCE)

        self.assertEqual(get.call_count, 1, "the delegate was dialled anyway")

    def test_a_handle_delegated_inside_this_network_discovers_nobody(self):
        with (
            _resolving({ASKED: A_PUBLIC_ADDRESS, DELEGATE: "169.254.169.254"}),
            patch("fedi.utils.dialling.get") as get,
        ):
            get.side_effect = [a_redirect_to(DELEGATED), _a_descriptor()]

            with self.assertRaises(ServerUnreachable):
                discover_actor("alice", ASKED)

    def test_a_chain_of_delegations_still_ends(self):
        # Each hop is a fresh host, so the rule that stops a loop on one host does not apply: the
        # count bounds this one.
        onwards = [f"hop{n}.example" for n in range(9)]
        hops = [f"https://{host}/.well-known/webfinger?resource={RESOURCE}" for host in onwards]
        with (
            _resolving(dict.fromkeys([ASKED, *onwards], A_PUBLIC_ADDRESS)),
            patch("fedi.utils.dialling.get") as get,
        ):
            get.side_effect = [a_redirect_to(hop) for hop in hops]

            with self.assertRaises(requests.TooManyRedirects):
                webfinger_document(ASKED, RESOURCE)
