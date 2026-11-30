"""What it costs this server to read a library at an address a member chose.

Each case spends the server without tripping a read timeout.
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
    # The guard is pinned in test_address.
    with patch.object(
        jellyfin_connector, "checked_base_url", return_value=(AN_ADDRESS, WHERE_IT_LIVES)
    ):
        return JellyfinConnector(AN_ADDRESS, "a-key")


class PagingTests(SimpleTestCase):
    def test_a_full_page_of_nothing_readable_still_ends_the_run(self):
        # The cap counts what the far side sent, not what was kept: a cap on kept rows would ask a
        # server of non-library rows for ever.
        patcher, sent = answering(_Response(a_page(*([None] * 5))))
        with patcher:
            items = a_connector().library("someone", page=5, cap=20)

        self.assertEqual(items, [])
        self.assertEqual(len(sent.calls), 4)

    def test_a_short_page_ends_the_question_it_answers_and_no_other(self):
        # A library is asked in several narrow questions and a short page ends one. The stub answers
        # all with the same film, as the far side does for played and starred.
        patcher, sent = answering(_Response(a_page({"Id": "a", "Type": "Movie"})))
        with patcher:
            items = a_connector().library("someone", page=5, cap=20)

        self.assertEqual(len(items), 1)
        self.assertEqual(len(sent.calls), len(jellyfin_connector.LIBRARY_PASSES))

    def test_what_is_asked_for_is_what_a_member_touched_rather_than_their_library(self):
        # Asking for everything meant tens of thousands of episode rows, nearly all thrown away.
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
        # Seasons come down whole: a season's own row alone states its episode count.
        self.assertIn("ChildCount", asked[3]["fields"])

    def test_an_answer_that_is_not_a_library_says_which_of_the_two_things_is_wrong(self):
        patcher, _sent = answering(_Response([b'{"Nothing": true}']))
        with patcher, self.assertRaises(UnreachableServer) as refused:
            a_connector().library("someone")

        self.assertEqual(refused.exception.reason, Refusal.NOT_JELLYFIN)


class BodyTests(SimpleTestCase):
    def test_a_body_past_the_cap_is_refused_before_it_has_all_been_taken_in(self):
        # Measured as it arrives: a size asked afterwards is already held.
        oversized = [b"x" * (MAX_PAGE_BYTES // 2)] * 4
        patcher, _sent = answering(_Response(oversized))
        with patcher, self.assertRaises(UnreachableServer) as refused:
            a_connector().whoami()

        self.assertEqual(refused.exception.reason, Refusal.TOO_LARGE)

    def test_the_answer_is_asked_for_uncompressed(self):
        # A compressed answer is measured only after expansion: four megabytes of one byte become
        # gigabytes.
        patcher, sent = answering(_Response([b"{}"]))
        with patcher:
            a_connector().whoami()

        self.assertEqual(sent.calls[0][1]["headers"]["Accept-Encoding"], "identity")

    def test_each_exchange_is_bounded_as_a_whole_by_the_fetchs_deadline(self):
        # A read timeout bounds one read: a byte before each expiry holds a worker unless the
        # exchange has an end.
        patcher, sent = answering(_Response(a_page()))
        with patcher:
            a_connector().library("someone")

        bounds = [kwargs["within"] for _url, kwargs in sent.calls]
        self.assertTrue(all(0 < bound <= jellyfin_connector.TOTAL_SECONDS for bound in bounds))

    def test_a_body_that_never_finishes_arriving_is_given_up_on(self):
        # One byte every nine seconds trips no read timeout. The clock is read once for the deadline
        # and once per piece.
        patcher, _sent = answering(_Response([b"x"] * 10))
        clock = patch.object(media_server.time, "monotonic", side_effect=[0.0, 1000.0])
        with patcher, clock, self.assertRaises(UnreachableServer) as refused:
            a_connector().whoami()

        self.assertEqual(refused.exception.reason, Refusal.TOO_SLOW)
