"""The Wikidata client: what it asks, how it names itself, and how it says no.

Faked at the one door it dials, :func:`requests.request` under
:mod:`connectors._http`, so the query, the headers and the reading of the answer
are the real ones.
"""

import json
from datetime import UTC, datetime, timedelta
from email.utils import format_datetime
from unittest.mock import patch

import requests
from django.test import SimpleTestCase

from connectors import _http
from connectors.wikidata_connector import (
    BATCH,
    DEFAULT_RETRY_AFTER,
    MAX_RETRY_AFTER,
    WikidataBusy,
    WikidataConnector,
    WikidataError,
)
from moviebuff.catalogues import MOVIE, TV

AGENT = "MovieBuff/0.1.0 (https://example.com) python-requests/2"
ENTITY = "http://www.wikidata.org/entity/"


class _Raw:
    def __init__(self, body):
        self._body = body

    def stream(self, size, decode_content=False):
        yield self._body


class _Response:
    def __init__(self, body=b"", *, status=200, headers=None):
        self.status_code = status
        self.headers = headers or {}
        self.raw = _Raw(body)

    def __enter__(self):
        return self

    def __exit__(self, *_):
        return False


def answering(response):
    def request(method, url, **kwargs):
        request.calls.append((method, url, kwargs))
        if isinstance(response, Exception):
            raise response
        return response

    request.calls = []
    return patch.object(_http.requests, "request", side_effect=request), request


def row(tmdb, qid, prop=None, value=None, modified="2026-11-01T10:00:00Z"):
    found = {
        "tmdb": {"type": "literal", "value": str(tmdb)},
        "item": {"type": "uri", "value": ENTITY + qid},
        "modified": {"type": "literal", "value": modified},
    }
    if prop:
        found["property"] = {"type": "uri", "value": ENTITY + prop}
        found["value"] = {"type": "literal", "value": value}
    return found


def results(*rows):
    return _Response(json.dumps({"results": {"bindings": list(rows)}}).encode())


class AskingTests(SimpleTestCase):
    def test_a_batch_is_one_query_naming_every_number_by_the_kinds_property(self):
        patcher, sent = answering(results())
        with patcher:
            WikidataConnector(AGENT).items_for(MOVIE, [603, 98])

        method, url, kwargs = sent.calls[0]
        self.assertEqual((method, url), ("POST", "https://query.wikidata.org/sparql"))
        query = kwargs["data"]["query"]
        self.assertIn("wdt:P4947", query)
        self.assertIn('"98" "603"', query)
        self.assertEqual(len(sent.calls), 1)

    def test_a_series_is_looked_up_by_tmdbs_series_property(self):
        patcher, sent = answering(results())
        with patcher:
            WikidataConnector(AGENT).items_for(TV, [1396])

        self.assertIn("wdt:P4983", sent.calls[0][2]["data"]["query"])

    def test_it_says_who_it_is_and_asks_for_results_it_can_read(self):
        patcher, sent = answering(results())
        with patcher:
            WikidataConnector(AGENT).items_for(MOVIE, [98])

        kwargs = sent.calls[0][2]
        self.assertEqual(kwargs["headers"]["User-Agent"], AGENT)
        self.assertEqual(kwargs["headers"]["Accept"], "application/sparql-results+json")
        self.assertIs(kwargs["allow_redirects"], False)
        self.assertIsNotNone(kwargs["timeout"])

    def test_nothing_is_asked_for_no_numbers(self):
        patcher, sent = answering(results())
        with patcher:
            self.assertEqual(WikidataConnector(AGENT).items_for(MOVIE, []), {})

        self.assertEqual(sent.calls, [])

    def test_more_than_a_batch_is_refused_rather_than_sent(self):
        with self.assertRaises(ValueError):
            WikidataConnector(AGENT).items_for(MOVIE, range(1, BATCH + 2))

    def test_it_is_never_pointed_anywhere_but_https(self):
        with self.assertRaises(ValueError):
            WikidataConnector(AGENT, url="http://query.wikidata.org/sparql")

    def test_it_refuses_to_go_out_without_naming_itself(self):
        # Wikimedia answers a client with no User-Agent of its own with a 403.
        with self.assertRaises(ValueError):
            WikidataConnector("")


class ReadingTests(SimpleTestCase):
    def ask(self, *rows):
        patcher, _sent = answering(results(*rows))
        with patcher:
            return WikidataConnector(AGENT).items_for(MOVIE, [98, 603])

    def test_rows_fold_into_one_item_with_every_value_of_every_property(self):
        found = self.ask(
            row(98, "Q128518", "P345", "tt0172495"),
            row(98, "Q128518", "P6127", "gladiator-2000"),
            row(98, "Q128518", "P214", "1"),
            row(98, "Q128518", "P214", "2"),
        )

        (item,) = found[98]
        self.assertEqual(item.qid, "Q128518")
        self.assertEqual(item.modified, datetime(2026, 11, 1, 10, tzinfo=UTC))
        self.assertEqual(
            item.claims, {"P345": ("tt0172495",), "P6127": ("gladiator-2000",), "P214": ("1", "2")}
        )

    def test_an_item_with_no_identifier_beyond_tmdbs_is_still_an_item(self):
        (item,) = self.ask(row(98, "Q128518"))[98]

        self.assertEqual(item.claims, {})

    def test_a_number_no_item_carries_is_absent(self):
        self.assertNotIn(603, self.ask(row(98, "Q128518")))

    def test_a_number_two_items_carry_is_given_both(self):
        found = self.ask(row(98, "Q1"), row(98, "Q2"))

        self.assertEqual([item.qid for item in found[98]], ["Q1", "Q2"])

    def test_tmdbs_own_numbers_are_not_kept_as_identifiers(self):
        # They are the rows' anchors, held on the rows already.
        (item,) = self.ask(row(98, "Q1", "P4947", "98"), row(98, "Q1", "P4983", "4"))[98]

        self.assertEqual(item.claims, {})


class RefusalTests(SimpleTestCase):
    def ask(self, response):
        patcher, _sent = answering(response)
        with patcher:
            return WikidataConnector(AGENT).items_for(MOVIE, [98])

    def test_a_service_asking_to_slow_down_says_how_long(self):
        with self.assertRaises(WikidataBusy) as raised:
            self.ask(_Response(status=429, headers={"Retry-After": "120"}))

        self.assertEqual(raised.exception.retry_after, 120)

    def test_a_wait_given_as_a_date_is_read_as_one(self):
        when = format_datetime(datetime.now(UTC) + timedelta(minutes=5), usegmt=True)

        with self.assertRaises(WikidataBusy) as raised:
            self.ask(_Response(status=429, headers={"Retry-After": when}))

        self.assertAlmostEqual(raised.exception.retry_after, 300, delta=5)

    def test_a_wait_not_given_or_not_readable_is_a_minute(self):
        for headers in ({}, {"Retry-After": "soon"}):
            with self.subTest(headers=headers), self.assertRaises(WikidataBusy) as raised:
                self.ask(_Response(status=503, headers=headers))
            self.assertEqual(raised.exception.retry_after, DEFAULT_RETRY_AFTER)

    def test_a_wait_past_an_hour_is_cut_to_one(self):
        with self.assertRaises(WikidataBusy) as raised:
            self.ask(_Response(status=429, headers={"Retry-After": "86400"}))

        self.assertEqual(raised.exception.retry_after, MAX_RETRY_AFTER)

    def test_any_other_failure_is_an_error_never_an_empty_answer(self):
        # An outage read as "Wikidata has nothing" would mark the batch as asked.
        for response in (
            _Response(status=500),
            _Response(status=302, headers={"Location": "https://elsewhere.example/"}),
            _Response(b"<html>"),
            _Response(b'{"head": {}}'),
            requests.ConnectionError("down"),
        ):
            with self.subTest(response=response), self.assertRaises(WikidataError):
                self.ask(response)
