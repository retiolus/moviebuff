"""What a server says about itself and its accounts is read capped, like any of its documents."""

import gzip
import tracemalloc
from unittest.mock import patch

from django.core.cache import cache
from django.test import TestCase

from fedi.tests.fakes import A_PUBLIC_ADDRESS, streamed_answer
from fedi.utils import FETCH_MAX_BYTES, nodeinfo_of_host, webfinger_document

SQUEEZED = gzip.compress(b'{"links": [], "content": "' + b"x" * (32 * FETCH_MAX_BYTES) + b'"}')


class DiscoveryReadBoundsTests(TestCase):
    def setUp(self):
        cache.clear()
        judged = patch("fedi.utils.checked_addresses", return_value=[A_PUBLIC_ADDRESS])
        judged.start()
        self.addCleanup(judged.stop)

    def peak_of(self, read):
        tracemalloc.start()
        try:
            # Only the body is measured: noting the server is a query, not the read.
            with (
                patch("fedi.services.servers.fetched_from"),
                patch(
                    "fedi.utils.dialling.get",
                    side_effect=lambda *_a, **_k: streamed_answer(SQUEEZED, encoding="gzip"),
                ),
            ):
                found = read()
            _now, peak = tracemalloc.get_traced_memory()
        finally:
            tracemalloc.stop()
        return found, peak

    def test_a_small_compressed_webfinger_answer_is_never_inflated_past_the_cap(self):
        (status, document), peak = self.peak_of(
            lambda: webfinger_document("peer.example", "acct:alice@peer.example")
        )

        self.assertEqual((status, document), (200, {}))
        self.assertLess(peak, 4 * FETCH_MAX_BYTES)

    def test_a_small_compressed_nodeinfo_answer_is_never_inflated_past_the_cap(self):
        document, peak = self.peak_of(
            lambda: nodeinfo_of_host("peer.example", "https://peer.example/nodeinfo/2.1")
        )

        self.assertEqual(document, {})
        self.assertLess(peak, 4 * FETCH_MAX_BYTES)

    def test_a_small_compressed_nodeinfo_discovery_is_never_inflated_past_the_cap(self):
        document, peak = self.peak_of(lambda: nodeinfo_of_host("peer.example"))

        self.assertEqual(document, {})
        self.assertLess(peak, 4 * FETCH_MAX_BYTES)

    def test_every_read_here_asks_for_a_stream_within_a_deadline(self):
        for read in (
            lambda: webfinger_document("peer.example", "acct:alice@peer.example"),
            lambda: nodeinfo_of_host("peer.example", "https://peer.example/nodeinfo/2.1"),
        ):
            with patch("fedi.utils.dialling.get", return_value=streamed_answer(b"{}")) as dialled:
                read()

            self.assertTrue(dialled.call_args.kwargs["stream"])
            self.assertGreater(dialled.call_args.kwargs["within"], 0)

    def test_a_webfinger_answer_nested_past_what_json_can_read_is_no_document(self):
        with patch("fedi.utils.dialling.get", return_value=streamed_answer(b"[" * 20_000)):
            self.assertEqual(
                webfinger_document("peer.example", "acct:alice@peer.example"), (200, {})
            )

    def test_a_nodeinfo_answer_nested_past_what_json_can_read_is_no_document(self):
        with patch("fedi.utils.dialling.get", return_value=streamed_answer(b"[" * 20_000)):
            self.assertEqual(nodeinfo_of_host("peer.example"), {})
