"""A peer's answer read again by the refresher is bounded like any other read of it."""

import gzip
import json
import time
import tracemalloc
from datetime import timedelta
from unittest.mock import patch

from django.core.cache import cache
from django.test import TestCase, override_settings
from django.utils import timezone

from fedi.models import FediRemoteState
from fedi.services import refresher
from fedi.tests.fakes import A_PUBLIC_ADDRESS, HeaderDrip, streamed_answer
from fedi.utils import FETCH_MAX_BYTES

NOTE = "https://remote.example/notes/list-1/"


@override_settings(FEDI_SIGNED_FETCH_ENABLED=False)
class RefresherReadBoundsTests(TestCase):
    def setUp(self):
        judged = patch.object(refresher, "checked_addresses", return_value=[A_PUBLIC_ADDRESS])
        judged.start()
        self.addCleanup(judged.stop)

    def test_a_document_is_read_through_the_cap(self):
        with patch.object(
            refresher, "signed_get", return_value=streamed_answer(b'{"type": "Note"}')
        ):
            status, data, _resp = refresher._http_get_ap(NOTE)

        self.assertEqual((status, data), (200, {"type": "Note"}))

    def test_an_answer_past_the_cap_is_no_document(self):
        too_much = b'{"type": "Note", "content": "' + b"x" * FETCH_MAX_BYTES + b'"}'
        with patch.object(refresher, "signed_get", return_value=streamed_answer(too_much)):
            status, data, _resp = refresher._http_get_ap(NOTE)

        self.assertEqual((status, data), (200, None))

    def test_a_small_compressed_answer_is_never_inflated_past_the_cap(self):
        squeezed = gzip.compress(b'{"content": "' + b"x" * (32 * FETCH_MAX_BYTES) + b'"}')
        tracemalloc.start()
        try:
            with patch.object(
                refresher, "signed_get", return_value=streamed_answer(squeezed, encoding="gzip")
            ):
                _status, data, _resp = refresher._http_get_ap(NOTE)
            _now, peak = tracemalloc.get_traced_memory()
        finally:
            tracemalloc.stop()

        self.assertIsNone(data)
        self.assertLess(peak, 4 * FETCH_MAX_BYTES)

    def test_an_answer_nested_past_what_json_can_read_is_no_document(self):
        answer = streamed_answer(b"[" * 20_000)
        with patch.object(refresher, "signed_get", return_value=answer):
            status, data, _resp = refresher._http_get_ap(NOTE)

        self.assertEqual((status, data), (200, None))

    def test_a_peer_answering_past_what_json_can_read_is_backed_off_and_the_sweep_goes_on(self):
        cache.clear()
        self.addCleanup(cache.clear)
        now = timezone.now()
        evil, good = (
            FediRemoteState.objects.create(
                ap_id=f"https://{host}/users/eve",
                kind=FediRemoteState.ACTOR,
                host=host,
                next_retry_at=now - timedelta(minutes=1),
            )
            for host in ("evil.example", "good.example")
        )
        person = {"id": good.ap_id, "type": "Person", "inbox": f"{good.ap_id}/inbox"}
        answers = {
            evil.ap_id: lambda: streamed_answer(b"[" * 20_000),
            good.ap_id: lambda: streamed_answer(json.dumps(person).encode()),
        }
        with patch.object(refresher, "signed_get", side_effect=lambda url, **_: answers[url]()):
            refresher.refresh_states([evil, good])

        evil.refresh_from_db()
        good.refresh_from_db()
        self.assertGreater(evil.next_retry_at, now)
        self.assertIsNotNone(good.last_success_at)

    def test_an_answer_whose_headers_drip_is_given_up_with_its_deadline(self):
        with (
            HeaderDrip(seconds=4, body=b'{"type": "Note"}') as peer,
            patch.object(refresher, "checked_addresses", return_value=["127.0.0.1"]),
            patch.object(refresher, "FETCH_BODY_SECONDS", 0.5, create=True),
        ):
            started = time.monotonic()
            status, data, _resp = refresher._http_get_ap(peer.url("/notes/1/"), timeout=0.5)

        self.assertEqual((status, data), (0, None))
        self.assertLess(time.monotonic() - started, 3)
