"""A fetch dials the address it checked, not the one the name gives next.

Between the check and the connection a name is free to change its mind, and a
peer that means us harm changes it on purpose: public while it is being judged,
127.0.0.1 once the judging is over. The checked address is therefore carried all
the way down to the socket, and the name is never asked twice.
"""

import socket
from unittest.mock import Mock, patch

import requests
from django.test import TestCase, override_settings

from fedi.services import collections, refresher
from fedi.tests.fakes import A_PUBLIC_ADDRESS
from fedi.utils import fetch_ap_object
from moviebuff import dialling

NOTE = "https://peer.example/notes/1"
PEER = "https://peer.example/actors/bob"
PAGE = "https://peer.example/actors/bob/outbox?page=1"
ANOTHER_PUBLIC_ADDRESS = "198.51.100.9"


def _a_page():
    """Return an answer shaped the way a collection page is read."""
    page = Mock()
    page.status_code = 200
    page.headers = {"Content-Type": "application/activity+json"}
    page.content = b'{"type": "OrderedCollectionPage", "orderedItems": []}'
    page.json.return_value = {"type": "OrderedCollectionPage", "orderedItems": []}
    return page


def _refusing(dialled, *, answering=()):
    """Record every address dialled, and refuse all but those in ``answering``."""

    def dial(address, *args, **kwargs):
        dialled.append(address)
        if address[0] in answering:
            return socket.socket()
        raise ConnectionRefusedError("nobody home")

    return patch("urllib3.util.connection.create_connection", side_effect=dial)


def _resolving(*answers):
    """Answer the lookups with these addresses in turn, then keep to the last.

    A name is free to change its mind between two questions, which is the whole
    subject here; one that is only asked once keeps the answer it was given.
    """
    said = [[(socket.AF_INET, None, None, "", (address, 443))] for address in answers]

    def resolve(*_args, **_kwargs):
        return said.pop(0) if len(said) > 1 else said[0]

    return patch("fedi.utils.socket.getaddrinfo", side_effect=resolve)


class DialWhatWasCheckedTests(TestCase):
    def test_the_socket_goes_to_the_address_it_was_given(self):
        dialled = []
        with _refusing(dialled), self.assertRaises(requests.ConnectionError):
            dialling.get(NOTE, [A_PUBLIC_ADDRESS], timeout=1)

        self.assertEqual(dialled, [(A_PUBLIC_ADDRESS, 443)])

    def test_a_first_address_that_answers_nothing_falls_to_the_next(self):
        # A peer whose AAAA record leads nowhere is still a peer this server has
        # always reached at its second address, and pinning must not cost that.
        dialled = []
        with _refusing(dialled), self.assertRaises(requests.ConnectionError):
            dialling.get(NOTE, [A_PUBLIC_ADDRESS, ANOTHER_PUBLIC_ADDRESS], timeout=1)

        self.assertEqual(dialled, [(A_PUBLIC_ADDRESS, 443), (ANOTHER_PUBLIC_ADDRESS, 443)])

    def test_nothing_checked_means_nothing_dialled(self):
        # If the pinning ever comes unwired, the fetch fails rather than quietly
        # going back to resolving the name on the way out.
        dialled = []
        with _refusing(dialled), self.assertRaises(requests.ConnectionError):
            dialling.get(NOTE, [], timeout=1)

        self.assertEqual(dialled, [])


@override_settings(ACTIVITYPUB_DOMAIN="https://example.com")
class ANameIsAskedOnceTests(TestCase):
    def test_a_name_that_answers_differently_is_dialled_where_it_was_checked(self):
        dialled = []
        with (
            _resolving(A_PUBLIC_ADDRESS, "127.0.0.1") as lookup,
            _refusing(dialled),
        ):
            self.assertIsNone(fetch_ap_object(NOTE))

        self.assertEqual(
            dialled, [(A_PUBLIC_ADDRESS, 443)], "the socket did not go to the checked address"
        )
        self.assertEqual(lookup.call_count, 1, "the name was asked more than once")


@override_settings(ACTIVITYPUB_DOMAIN="https://example.com", ACTIVITYPUB_USER_AGENT="MovieBuff")
class TwoFetchesThatNeverAskedTests(TestCase):
    """The two fetches that used to dial a name nobody had judged at all.

    A collection page and a refreshed IRI are both addresses this server was
    given rather than ones it wrote, and both were dialled on the strength of
    where they came from: the host had vouched for itself. Where a host resolves
    is a separate question, and one that is only answered at the moment it is
    asked.

    Not every door on this server is judged even so. WebFinger and NodeInfo are
    still dialled by the name in a handle — and NodeInfo follows the address the
    document it just read names — and an activity is still posted to whatever a
    peer calls its inbox. Those are their own decisions, and none of them is
    made here.
    """

    def test_a_collection_page_is_dialled_at_the_address_it_was_judged_at(self):
        with (
            _resolving(A_PUBLIC_ADDRESS),
            patch("fedi.services.collections.signed_get") as get,
        ):
            get.return_value = _a_page()
            collections.fetch_page(PAGE, reference_uri=PEER)

        self.assertEqual(get.call_args.kwargs["addresses"], [A_PUBLIC_ADDRESS])

    def test_a_collection_page_inside_this_network_is_not_fetched(self):
        with _resolving("127.0.0.1"), patch("fedi.services.collections.signed_get") as get:
            self.assertIsNone(collections.fetch_page(PAGE, reference_uri=PEER))

        self.assertEqual(get.call_count, 0, "the page was dialled anyway")

    def test_a_refreshed_address_is_judged_again_before_it_is_read(self):
        with _resolving(A_PUBLIC_ADDRESS), patch("fedi.services.refresher.signed_get") as get:
            get.return_value = _a_page()
            refresher._http_get_ap(NOTE)

        self.assertEqual(get.call_args.kwargs["addresses"], [A_PUBLIC_ADDRESS])

    def test_an_address_that_now_answers_inside_is_not_read_again(self):
        # Stored when it was public, read back weeks later. What it resolves to
        # today is what a connection would use.
        with _resolving("169.254.169.254"), patch("fedi.services.refresher.signed_get") as get:
            self.assertEqual(refresher._http_get_ap(NOTE), (0, None, None))

        self.assertEqual(get.call_count, 0, "the address was read anyway")
