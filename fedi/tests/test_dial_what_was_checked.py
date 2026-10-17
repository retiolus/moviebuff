"""A fetch dials the address it checked, not the one the name gives next.

Between the check and the connection a name is free to change its mind, and a
peer that means us harm changes it on purpose: public while it is being judged,
127.0.0.1 once the judging is over. The checked address is therefore carried all
the way down to the socket, and the name is never asked twice.
"""

import socket
from unittest.mock import Mock, patch

import requests
from django.contrib.auth import get_user_model
from django.core.cache import cache
from django.test import TestCase, override_settings

from fedi.services import collections, refresher
from fedi.services.webfinger import ServerUnreachable, discover_actor
from fedi.tests.fakes import A_PUBLIC_ADDRESS
from fedi.utils import fetch_ap_object, nodeinfo_of_host, post_activity, webfinger_document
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

    The three that were left — WebFinger, NodeInfo and delivery — are judged
    now too, each in the class below.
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


def _a_descriptor():
    """The answer a WebFinger question gets when the account is there."""
    jrd = Mock()
    jrd.status_code = 200
    jrd.headers = {}
    jrd.json.return_value = {
        "links": [{"rel": "self", "type": "application/activity+json", "href": PEER}]
    }
    return jrd


def _naming(href):
    """A NodeInfo well-known document pointing at ``href``."""
    document = Mock()
    document.status_code = 200
    document.headers = {}
    document.raise_for_status.return_value = None
    document.json.return_value = {
        "links": [{"rel": "http://nodeinfo.diaspora.software/ns/schema/2.1", "href": href}]
    }
    return document


@override_settings(ACTIVITYPUB_DOMAIN="https://example.com", ACTIVITYPUB_USER_AGENT="MovieBuff")
class TheThreeDoorsThatWereLeftTests(TestCase):
    """Discovery, self-description and delivery, judged like everything else.

    Each is a name this server did not write: one typed into a search box, one
    lifted out of a peer's own document, one a peer calls its inbox. They were
    dialled as names for as long as there was no tool to do better, and the last
    of them writes — a signed request, delivered wherever the name led.
    """

    def setUp(self):
        cache.clear()

    def test_a_webfinger_question_goes_to_the_address_it_was_checked_at(self):
        with _resolving(A_PUBLIC_ADDRESS), patch("fedi.utils.dialling.get") as get:
            get.return_value = _a_descriptor()
            status, document = webfinger_document("peer.example", "acct:alice@peer.example")

        self.assertEqual((status, document["links"][0]["href"]), (200, PEER))
        self.assertEqual(get.call_args.args[1], [A_PUBLIC_ADDRESS])

    def test_a_handle_that_resolves_inside_this_network_is_not_asked(self):
        # The name comes from a search box, so this is the one door a stranger
        # can aim without being a peer at all.
        with _resolving("127.0.0.1"), patch("fedi.utils.dialling.get") as get:
            with self.assertRaises(ServerUnreachable):
                discover_actor("alice", "peer.example")

        self.assertEqual(get.call_count, 0, "the handle was dialled anyway")

    def test_the_address_a_nodeinfo_document_names_is_judged_on_its_own(self):
        # The first hop is this server's own address for a host; the second is
        # whatever that host wrote down, and it is the interesting one.
        with (
            _resolving(A_PUBLIC_ADDRESS, "169.254.169.254"),
            patch("fedi.utils.dialling.get") as get,
        ):
            get.return_value = _naming("https://peer.example/nodeinfo/2.1")
            self.assertEqual(nodeinfo_of_host("peer.example"), {})

        self.assertEqual(get.call_count, 1, "the address the document named was fetched")

    def test_a_nodeinfo_document_that_stays_public_is_read(self):
        with _resolving(A_PUBLIC_ADDRESS), patch("fedi.utils.dialling.get") as get:
            read = Mock()
            read.status_code = 200
            read.headers = {}
            read.raise_for_status.return_value = None
            read.json.return_value = {"software": {"name": "moviebuff"}}
            get.side_effect = [_naming("https://peer.example/nodeinfo/2.1"), read]
            self.assertEqual(nodeinfo_of_host("peer.example"), {"software": {"name": "moviebuff"}})

        self.assertEqual(get.call_count, 2)

    def test_an_inbox_that_resolves_inside_this_network_is_not_delivered_to(self):
        actor = get_user_model().objects.create_user("alice", password="x").fediactor
        with _resolving("127.0.0.1"), patch("fedi.utils.dialling.request") as post:
            self.assertIsNone(
                post_activity(actor, "https://peer.example/inbox", {"type": "Create"})
            )

        self.assertEqual(post.call_count, 0, "the activity went out anyway")

    def test_a_delivery_follows_no_redirect(self):
        # A signature is made for one host and one path. Following "put it over
        # there" is handing a peer this server's signed request to replay.
        actor = get_user_model().objects.create_user("bob", password="x").fediactor
        with _resolving(A_PUBLIC_ADDRESS), patch("fedi.utils.dialling.request") as post:
            post.return_value = Mock(status_code=202)
            post_activity(actor, "https://peer.example/inbox", {"type": "Create"})

        self.assertEqual(post.call_args.kwargs["addresses"], [A_PUBLIC_ADDRESS])
        self.assertFalse(post.call_args.kwargs["allow_redirects"])


class APinnedCallFollowsNothingTests(TestCase):
    """A redirect is a second address, and the pinning was checked for the first.

    Letting ``requests`` walk it hands the walk back to the name — and a hop to
    ``http://`` leaves the pinning altogether, because only ``https`` is mounted.
    Both halves were open: the fetches that walk their own hops said so, and the
    ones that did not were following on the library's default.
    """

    def test_a_pinned_call_does_not_follow_on_its_own(self):
        with patch("moviebuff.dialling.session") as opened:
            dialling.get(NOTE, [A_PUBLIC_ADDRESS], timeout=1)

        sent = opened.return_value.__enter__.return_value.request
        self.assertFalse(sent.call_args.kwargs["allow_redirects"])

    def test_a_caller_that_walks_its_own_hops_still_says_so(self):
        with patch("moviebuff.dialling.session") as opened:
            dialling.request("GET", NOTE, addresses=[A_PUBLIC_ADDRESS], allow_redirects=True)

        sent = opened.return_value.__enter__.return_value.request
        self.assertTrue(sent.call_args.kwargs["allow_redirects"])

    def test_a_scheme_the_pinning_cannot_hold_is_refused(self):
        # Only https is mounted, so http would be dialled by name — the one
        # thing this module exists to prevent.
        with self.assertRaises(requests.exceptions.InvalidURL):
            dialling.get("http://peer.example/notes/1", [A_PUBLIC_ADDRESS], timeout=1)

    def test_nodeinfo_does_not_walk_off_its_own_hop(self):
        # The document's own address is fetched as a hop of its own, judged on
        # its own terms; what it answers with is not followed from here.
        with _resolving(A_PUBLIC_ADDRESS), patch("moviebuff.dialling.session") as opened:
            answer = opened.return_value.__enter__.return_value.request.return_value
            answer.status_code = 200
            answer.raise_for_status.return_value = None
            answer.json.return_value = {"links": []}
            nodeinfo_of_host("peer.example")

        sent = opened.return_value.__enter__.return_value.request
        self.assertFalse(sent.call_args.kwargs["allow_redirects"])
