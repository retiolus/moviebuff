"""A remote collection is hostile input; the walk has to stay bounded."""

import gzip
import io
import json
import time
import tracemalloc
from unittest.mock import patch

import requests
import urllib3
from django.test import SimpleTestCase, override_settings

from fedi.services.collections import (
    MAX_BODY_BYTES,
    collection_items,
    collection_pages,
    fetch_page,
)
from fedi.tests.fakes import (
    A_PUBLIC_ADDRESS,
    Dripping,
    HeaderDrip,
    ServedBody,
    streamed_answer,
)

AP_CT = "application/activity+json"


class FakeResponse:
    def __init__(self, payload, *, status=200, content_type=AP_CT):
        self.status_code = status
        self.headers = {"Content-Type": content_type}
        self.signed_by = None
        body = payload if isinstance(payload, bytes) else json.dumps(payload).encode()
        self.raw = ServedBody(body)

    def close(self):
        pass


class DrippingResponse(FakeResponse):
    def __init__(self, payload, clock):
        super().__init__(payload)
        self.raw = Dripping(self.raw, clock)

    @property
    def content(self):
        """All of the body, the way `requests` reads one it was not asked to stream."""
        return self.raw.read()


@override_settings(ACTIVITYPUB_USER_AGENT="MovieBuff")
class CollectionWalkTests(SimpleTestCase):
    def setUp(self):
        # A page is dialled at an address that was judged, so the names these
        # walks are written against have to be ones this server would dial. The
        # check is stood in for rather than the resolver, so that no test here
        # reaches for a name at all — what it refuses is its own test, below.
        judged = patch(
            "fedi.services.collections.checked_addresses", return_value=[A_PUBLIC_ADDRESS]
        )
        judged.start()
        self.addCleanup(judged.stop)

    def _pages(self, mapping):
        def fake_get(url, **kwargs):
            return FakeResponse(mapping[url])

        return fake_get

    def test_it_follows_first_then_next(self):
        pages = {
            "https://remote.example/outbox": {
                "type": "OrderedCollection",
                "first": "https://remote.example/outbox?page=1",
            },
            "https://remote.example/outbox?page=1": {
                "type": "OrderedCollectionPage",
                "orderedItems": [{"id": "a"}, {"id": "b"}],
                "next": "https://remote.example/outbox?page=2",
            },
            "https://remote.example/outbox?page=2": {
                "type": "OrderedCollectionPage",
                "orderedItems": [{"id": "c"}],
            },
        }
        with patch("fedi.services.collections.signed_get", self._pages(pages)):
            items = collection_items(
                "https://remote.example/outbox",
                reference_uri="https://remote.example/users/bob",
            )
        self.assertEqual([i["id"] for i in items], ["a", "b", "c"])

    def test_it_stops_at_the_page_budget(self):
        page = {
            "type": "OrderedCollectionPage",
            "orderedItems": [{"id": "x"}],
            "next": "https://remote.example/outbox?page=next",
        }
        calls = []

        def fake_get(url, **kwargs):
            calls.append(url)
            return FakeResponse(page)

        with patch("fedi.services.collections.signed_get", fake_get):
            collection_items(
                "https://remote.example/outbox",
                reference_uri="https://remote.example/users/bob",
                max_pages=2,
            )
        self.assertLessEqual(len(calls), 3)

    def test_it_stops_at_the_item_budget(self):
        pages = {
            "https://remote.example/outbox": {
                "type": "OrderedCollectionPage",
                "orderedItems": [{"id": str(i)} for i in range(50)],
                "next": "https://remote.example/outbox?page=2",
            }
        }
        with patch("fedi.services.collections.signed_get", self._pages(pages)):
            items = collection_items(
                "https://remote.example/outbox",
                reference_uri="https://remote.example/users/bob",
                max_items=10,
            )
        self.assertEqual(len(items), 10)

    def test_it_refuses_a_page_that_leaves_the_host(self):
        with patch("fedi.services.collections.signed_get") as get:
            page = fetch_page(
                "https://elsewhere.example/outbox",
                reference_uri="https://remote.example/users/bob",
            )
        self.assertIsNone(page)
        get.assert_not_called()

    def test_it_refuses_a_page_that_is_not_over_https(self):
        with patch("fedi.services.collections.signed_get") as get:
            self.assertIsNone(fetch_page("http://remote.example/outbox"))
        get.assert_not_called()

    def test_it_refuses_a_page_that_is_not_activitystreams(self):
        with patch(
            "fedi.services.collections.signed_get",
            lambda url, **kw: FakeResponse({"items": []}, content_type="text/html"),
        ):
            self.assertIsNone(fetch_page("https://remote.example/outbox"))

    def test_it_refuses_an_oversized_page(self):
        payload = json.dumps({"orderedItems": ["x" * 2_000_000]}).encode()
        with patch(
            "fedi.services.collections.signed_get",
            lambda url, **kw: FakeResponse(payload),
        ):
            self.assertIsNone(fetch_page("https://remote.example/outbox"))

    def test_a_small_compressed_page_is_never_inflated_past_the_cap(self):
        inflated = 32 * MAX_BODY_BYTES
        squeezed = gzip.compress(b'{"orderedItems": ["' + b"x" * inflated + b'"]}')
        answer = requests.Response()
        answer.status_code = 200
        answer.headers["Content-Type"] = AP_CT
        answer.raw = urllib3.HTTPResponse(
            body=io.BytesIO(squeezed),
            headers={"Content-Encoding": "gzip"},
            status=200,
            preload_content=False,
        )
        answer.signed_by = None

        tracemalloc.start()
        try:
            with patch("fedi.services.collections.signed_get", return_value=answer):
                self.assertIsNone(fetch_page("https://remote.example/outbox"))
            _now, peak = tracemalloc.get_traced_memory()
        finally:
            tracemalloc.stop()

        self.assertLess(peak, 4 * MAX_BODY_BYTES)

    def test_a_page_nested_past_what_json_can_read_gives_nothing(self):
        answer = streamed_answer(b"[" * 20_000)
        with patch("fedi.services.collections.signed_get", return_value=answer):
            self.assertIsNone(fetch_page("https://remote.example/outbox"))

    def test_a_page_sent_a_little_at_a_time_is_given_up(self):
        clock = Dripping.clock()
        answer = DrippingResponse({"orderedItems": []}, clock)

        with (
            patch("fedi.services.collections.signed_get", return_value=answer),
            patch("fedi.utils.time", monotonic=clock),
        ):
            self.assertIsNone(fetch_page("https://remote.example/outbox"))

    def test_a_page_whose_headers_drip_is_given_up_with_its_deadline(self):
        with (
            HeaderDrip(seconds=4, body=b'{"orderedItems": []}') as peer,
            patch("fedi.services.collections.checked_addresses", return_value=["127.0.0.1"]),
            patch("fedi.services.collections.TIMEOUT_S", 0.5),
            patch("fedi.services.collections.BODY_SECONDS", 0.5),
        ):
            started = time.monotonic()
            self.assertIsNone(fetch_page(peer.url("/outbox?page=1"), signed=False))

        self.assertLess(time.monotonic() - started, 3)

    def test_a_collection_that_points_at_itself_terminates(self):
        page = {
            "type": "OrderedCollectionPage",
            "orderedItems": [{"id": "loop"}],
            "next": "https://remote.example/outbox",
        }
        with patch(
            "fedi.services.collections.signed_get",
            lambda url, **kw: FakeResponse(page),
        ):
            items = collection_items(
                "https://remote.example/outbox",
                reference_uri="https://remote.example/users/bob",
                max_pages=10,
            )
        self.assertEqual(len(items), 2)

    def test_it_says_where_a_walk_stopped(self):
        pages = {
            "https://remote.example/outbox": {
                "type": "OrderedCollectionPage",
                "orderedItems": [{"id": "a"}],
                "next": "https://remote.example/outbox?page=2",
            }
        }
        with patch("fedi.services.collections.signed_get", self._pages(pages)):
            walked = list(
                collection_pages(
                    "https://remote.example/outbox",
                    reference_uri="https://remote.example/users/bob",
                    max_pages=1,
                )
            )
        self.assertEqual(walked, [([{"id": "a"}], "https://remote.example/outbox?page=2")])

    def test_a_walk_can_be_taken_up_again_from_there(self):
        pages = {
            "https://remote.example/outbox?page=2": {
                "type": "OrderedCollectionPage",
                "orderedItems": [{"id": "b"}],
            }
        }
        with patch("fedi.services.collections.signed_get", self._pages(pages)):
            walked = list(
                collection_pages(
                    "https://remote.example/outbox",
                    reference_uri="https://remote.example/users/bob",
                    start_url="https://remote.example/outbox?page=2",
                )
            )
        # Resumed where it was told to, and read no page above it.
        self.assertEqual(walked, [([{"id": "b"}], "")])

    def test_a_cursor_pointing_off_the_host_is_refused(self):
        with patch("fedi.services.collections.signed_get") as get:
            walked = list(
                collection_pages(
                    "https://remote.example/outbox",
                    reference_uri="https://remote.example/users/bob",
                    start_url="https://elsewhere.example/outbox?page=2",
                )
            )
        self.assertEqual(walked, [])
        get.assert_not_called()

    def test_a_collection_given_by_reference_is_dereferenced(self):
        """A note hangs its replies off itself as an id and a type, and no more.

        Read as a page that is an empty one, and every conversation came back
        empty with its address sitting right there in the object.
        """
        pages = {
            "https://remote.example/notes/1/replies": {
                "type": "Collection",
                "id": "https://remote.example/notes/1/replies",
                "items": ["https://mamot.example/notes/answer"],
            },
        }
        stub = {"id": "https://remote.example/notes/1/replies", "type": "Collection"}

        with patch("fedi.services.collections.signed_get", self._pages(pages)):
            items = collection_items(stub, reference_uri="https://remote.example/notes/1")

        self.assertEqual(items, ["https://mamot.example/notes/answer"])

    def test_a_collection_that_says_it_is_empty_is_believed(self):
        """Carrying nothing and saying nothing are told apart by the key, not the list."""
        with patch("fedi.services.collections.signed_get") as asked:
            items = collection_items(
                {"id": "https://remote.example/notes/1/replies", "type": "Collection", "items": []},
                reference_uri="https://remote.example/notes/1",
            )

        self.assertEqual(items, [])
        asked.assert_not_called()

    def test_it_reads_an_unordered_collection_too(self):
        pages = {
            "https://remote.example/outbox": {
                "type": "CollectionPage",
                "items": [{"id": "a"}],
            }
        }
        with patch("fedi.services.collections.signed_get", self._pages(pages)):
            items = collection_items("https://remote.example/outbox")
        self.assertEqual([i["id"] for i in items], ["a"])

    def test_a_walk_can_be_made_without_a_signature(self):
        asked = []

        def fake_get(url, **kwargs):
            asked.append(kwargs["signed"])
            return FakeResponse(
                {"type": "OrderedCollectionPage", "orderedItems": [], "next": f"{url}2"}
                if not url.endswith("2")
                else {"type": "OrderedCollectionPage", "orderedItems": []}
            )

        with patch("fedi.services.collections.signed_get", fake_get):
            pages = list(
                collection_pages(
                    "https://remote.example/lists/7/items?page=1",
                    reference_uri="https://remote.example/users/bob",
                    signed=False,
                )
            )

        self.assertEqual(len(pages), 2)
        self.assertEqual(asked, [False, False])
