"""A domain answering "that account is kept over there" is followed to it.

The redirect walk stays on the host that was asked for, everywhere but here: a
WebFinger reply may hand the whole question on to another domain (RFC7033 §3.1),
and that is how a split-domain setup answers about ``@alice@peer.example`` from
``social.example``. Refusing the hop costs us every server arranged that way.

Taking it costs nothing only as long as the second host is judged in its own
right. Nothing the first host said about it is worth anything: a domain that can
say "ask over there" can say "ask 127.0.0.1", and this is the one door a stranger
can aim by typing a handle into a search box.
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

# Public like `A_PUBLIC_ADDRESS`, and not it: the point of half of this is which
# of the two a hop is dialled at.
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
        # The addresses carried into the walk were checked for the first host.
        # Reusing them for the second sends the question to a machine that never
        # claimed to answer for it.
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
        # What the search box sees of the refusal above: a server that could not
        # be asked, and nothing said about somebody else's network.
        with (
            _resolving({ASKED: A_PUBLIC_ADDRESS, DELEGATE: "169.254.169.254"}),
            patch("fedi.utils.dialling.get") as get,
        ):
            get.side_effect = [a_redirect_to(DELEGATED), _a_descriptor()]

            with self.assertRaises(ServerUnreachable):
                discover_actor("alice", ASKED)

    def test_a_chain_of_delegations_still_ends(self):
        # Each hop is a fresh host, so the rule that stops a loop on one host
        # does not apply. What bounds this one is the count.
        onwards = [f"hop{n}.example" for n in range(9)]
        hops = [f"https://{host}/.well-known/webfinger?resource={RESOURCE}" for host in onwards]
        with (
            _resolving(dict.fromkeys([ASKED, *onwards], A_PUBLIC_ADDRESS)),
            patch("fedi.utils.dialling.get") as get,
        ):
            get.side_effect = [a_redirect_to(hop) for hop in hops]

            with self.assertRaises(requests.TooManyRedirects):
                webfinger_document(ASKED, RESOURCE)
