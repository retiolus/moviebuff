"""What it costs this server to read a library at an address a member chose.

The address is theirs, so everything on the far side of it is a stranger's
choice: how large the answer is, how fast it arrives, how many pages there turn
out to be, and whether any of it is a library at all. A timeout bounds one read
off a socket and nothing else, so each case below is a way of spending this
server without ever tripping one — a page of nothing readable that never ends, a
body that arrives a byte at a time, an answer that is small on the wire and
enormous once expanded.

Nothing here reaches the network. The address guard is stubbed out because it is
pinned next door, and what stands in for the server is a response object shaped
the way :mod:`requests` hands one over when the body is streamed.
"""

import json
from unittest.mock import patch
from urllib.parse import parse_qsl, urlparse

from django.test import SimpleTestCase

from connectors import jellyfin_connector, media_server
from connectors.jellyfin_connector import MAX_PAGE_BYTES, JellyfinConnector
from connectors.media_server import Refusal, UnreachableServer

AN_ADDRESS = "https://jellyfin.example.org"
# Where that name was judged to live, which is what the connector dials.
WHERE_IT_LIVES = ["93.184.216.34"]


class _Raw:
    """The streaming half of a response, which is what the connector reads from."""

    def __init__(self, chunks):
        self._chunks = chunks

    def stream(self, size, decode_content=False):
        yield from self._chunks


class _Response:
    def __init__(self, chunks, *, status=200, headers=None):
        self.status_code = status
        self.headers = headers or {}
        self.raw = _Raw(chunks)

    def __enter__(self):
        return self

    def __exit__(self, *_):
        return False


def answering(*responses):
    """Patch the request so each call gets the next of these, the last repeating.

    The verb is recorded beside the rest of what was sent rather than in front of
    it: reading a library is every call here, and a test that had to say "GET" in
    front of each one would be saying it about the only thing this file does.
    """
    given = list(responses)

    def call(method, url, **kwargs):
        call.calls.append((url, {**kwargs, "method": method}))
        return given[min(len(call.calls) - 1, len(given) - 1)]

    call.calls = []
    return patch.object(media_server.dialling, "request", side_effect=call), call


def a_page(*items):
    body = {"Items": list(items), "TotalRecordCount": len(items)}
    return [json.dumps(body).encode()]


def a_connector():
    # The guard is pinned in test_address; what is under test here is what
    # happens after an address has already been allowed through.
    with patch.object(
        jellyfin_connector, "checked_base_url", return_value=(AN_ADDRESS, WHERE_IT_LIVES)
    ):
        return JellyfinConnector(AN_ADDRESS, "a-key")


class PagingTests(SimpleTestCase):
    def test_a_full_page_of_nothing_readable_still_ends_the_run(self):
        # The cap counts what the far side sent, not what was worth keeping. A
        # server answering every page with two hundred things that are not
        # library rows leaves nothing kept, and a cap counting kept rows would
        # ask it again for ever — at an address the member chose.
        patcher, sent = answering(_Response(a_page(*([None] * 5))))
        with patcher:
            items = a_connector().library("someone", page=5, cap=20)

        self.assertEqual(items, [])
        self.assertEqual(len(sent.calls), 4)

    def test_a_short_page_ends_the_question_it_answers_and_no_other(self):
        # A library is asked for in several narrow questions rather than one wide
        # one, so a short page is the end of that question. The stub answers all
        # of them with the same film, which is also how the far side answers when
        # something is both played and starred — and one film is what comes back.
        patcher, sent = answering(_Response(a_page({"Id": "a", "Type": "Movie"})))
        with patcher:
            items = a_connector().library("someone", page=5, cap=20)

        self.assertEqual(len(items), 1)
        self.assertEqual(len(sent.calls), len(jellyfin_connector.LIBRARY_PASSES))

    def test_what_is_asked_for_is_what_a_member_touched_rather_than_their_library(self):
        # The whole of the fix: asking for everything meant tens of thousands of
        # episode rows down a home uplink, nearly all of them thrown away here —
        # and a cap that fell in an arbitrary place once a library was large.
        patcher, sent = answering(_Response(a_page()))
        with patcher:
            a_connector().library("account-1")

        asked = [dict(parse_qsl(urlparse(url).query)) for url, _kwargs in sent.calls]
        self.assertTrue(all(urlparse(url).path.endswith("/Items") for url, _k in sent.calls))
        self.assertTrue(all(one["userId"] == "account-1" for one in asked))
        # Films are asked for twice, once each way a member can have touched one.
        narrowed = [
            (one["includeItemTypes"], one.get("isPlayed"), one.get("isFavorite")) for one in asked
        ]
        self.assertEqual(
            narrowed,
            [
                ("Movie", "true", None),
                ("Movie", None, "true"),
                ("Series", None, None),
                ("Season", None, None),
                ("Episode", "true", None),
            ],
        )
        # Seasons come down whole because a season's own row is the only thing
        # that states how many episodes it holds — and without that, a run of
        # played episodes would be a season that always looked finished.
        self.assertIn("ChildCount", asked[3]["fields"])

    def test_an_answer_that_is_not_a_library_says_which_of_the_two_things_is_wrong(self):
        patcher, _sent = answering(_Response([b'{"Nothing": true}']))
        with patcher, self.assertRaises(UnreachableServer) as refused:
            a_connector().library("someone")

        self.assertEqual(refused.exception.reason, Refusal.NOT_JELLYFIN)


class BodyTests(SimpleTestCase):
    def test_a_body_past_the_cap_is_refused_before_it_has_all_been_taken_in(self):
        # Measured as it arrives. A size asked about afterwards is a size already
        # held, which is the whole of what the cap was for.
        oversized = [b"x" * (MAX_PAGE_BYTES // 2)] * 4
        patcher, _sent = answering(_Response(oversized))
        with patcher, self.assertRaises(UnreachableServer) as refused:
            a_connector().whoami()

        self.assertEqual(refused.exception.reason, Refusal.TOO_LARGE)

    def test_the_answer_is_asked_for_uncompressed(self):
        # A compressed answer would have to be expanded before it could be
        # measured, and expanding is where the cap stops meaning anything: four
        # megabytes of one repeated byte are several gigabytes by the time
        # anything here could count them.
        patcher, sent = answering(_Response([b"{}"]))
        with patcher:
            a_connector().whoami()

        self.assertEqual(sent.calls[0][1]["headers"]["Accept-Encoding"], "identity")

    def test_each_exchange_is_bounded_as_a_whole_by_the_fetchs_deadline(self):
        # A read timeout bounds one read off the socket; a server sending a byte
        # just before each one runs out, headers included, holds a worker for as
        # long as it likes unless the exchange itself has an end.
        patcher, sent = answering(_Response(a_page()))
        with patcher:
            a_connector().library("someone")

        bounds = [kwargs["within"] for _url, kwargs in sent.calls]
        self.assertTrue(all(0 < bound <= jellyfin_connector.TOTAL_SECONDS for bound in bounds))

    def test_a_body_that_never_finishes_arriving_is_given_up_on(self):
        # One byte every nine seconds trips no read timeout and holds a worker
        # for as long as the far side likes. The clock below is read once for the
        # deadline and once per piece that arrives.
        patcher, _sent = answering(_Response([b"x"] * 10))
        clock = patch.object(media_server.time, "monotonic", side_effect=[0.0, 1000.0])
        with patcher, clock, self.assertRaises(UnreachableServer) as refused:
            a_connector().whoami()

        self.assertEqual(refused.exception.reason, Refusal.TOO_SLOW)
