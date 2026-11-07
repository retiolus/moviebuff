"""The two ways a search for somebody elsewhere comes back with nothing.

They are not the same news. A server can say it has nobody by that name, or it
can say nothing at all — be down, time out, answer an error page from whatever
sits in front of it. Both used to arrive here as the same not-found, and the
search page reported the second as the first: it told a reader the account does
not exist, on the word of a server that had not spoken.
"""

import json
from unittest.mock import Mock, patch

import requests
from django.http import Http404
from django.test import TestCase

from fedi.services.webfinger import ServerUnreachable, discover_actor
from fedi.tests.fakes import ServedBody, resolving_publicly

ACTOR = "https://peer.example/users/alice"
FOUND = {"links": [{"rel": "self", "type": "application/activity+json", "href": ACTOR}]}


def answered(status=200, payload=None):
    """A WebFinger response the way :func:`discover_actor` reads one."""
    response = Mock()
    response.status_code = status
    response.raw = ServedBody(json.dumps({} if payload is None else payload).encode())
    return response


class ActorDiscoveryTests(TestCase):
    def setUp(self):
        # The question now travels to an address that has been checked, so a
        # name in a test has to look like one on the public internet before any
        # of these answers is reached at all.
        resolver = resolving_publicly()
        resolver.start()
        self.addCleanup(resolver.stop)

    def assert_not_found(self, **patches):
        with patch("fedi.utils.dialling.get", **patches), self.assertRaises(Http404) as raised:
            discover_actor("alice", "peer.example")
        # The unreachable case is a not-found too, so that a page which only
        # needs to stop still stops. This asserts the other one.
        self.assertNotIsInstance(raised.exception, ServerUnreachable)

    def assert_unreachable(self, **patches):
        with patch("fedi.utils.dialling.get", **patches), self.assertRaises(ServerUnreachable):
            discover_actor("alice", "peer.example")

    def test_a_server_saying_it_has_nobody_by_that_name(self):
        self.assert_not_found(return_value=answered(404))

    def test_a_descriptor_that_names_no_actor(self):
        """The account is theirs to serve, and they serve nothing federated."""
        self.assert_not_found(return_value=answered(200, {"links": []}))

    def test_a_server_answering_with_an_error(self):
        self.assert_unreachable(return_value=answered(502))

    def test_a_server_that_cannot_be_reached_at_all(self):
        self.assert_unreachable(side_effect=requests.ConnectionError)

    def test_a_server_that_takes_too_long(self):
        self.assert_unreachable(side_effect=requests.Timeout)

    def test_an_answer_that_is_not_a_descriptor(self):
        broken = answered(200)
        broken.json.side_effect = ValueError
        self.assert_unreachable(return_value=broken)

    def test_an_actor_document_that_cannot_be_read(self):
        """They said the account is there, then would not hand it over."""
        with (
            patch("fedi.utils.dialling.get", return_value=answered(200, FOUND)),
            patch("fedi.services.webfinger.fetch_actor", side_effect=requests.Timeout),
            self.assertRaises(ServerUnreachable),
        ):
            discover_actor("alice", "peer.example")

    def test_an_account_that_is_there_comes_back(self):
        document = {
            "id": ACTOR,
            "preferredUsername": "alice",
            "name": "Alice",
            "icon": {"url": "https://peer.example/alice.jpg"},
        }
        with (
            patch("fedi.utils.dialling.get", return_value=answered(200, FOUND)),
            patch("fedi.services.webfinger.fetch_actor", return_value=document),
        ):
            actor_id, data, display_name, avatar_url = discover_actor("alice", "peer.example")

        self.assertEqual(actor_id, ACTOR)
        self.assertEqual(data, document)
        self.assertEqual(display_name, "Alice")
        self.assertEqual(avatar_url, "https://peer.example/alice.jpg")
