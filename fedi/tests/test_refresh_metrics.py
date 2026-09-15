"""A counter that only ever climbs can only be read as a difference.

The refresh metrics are built once, at import, into the process-wide Prometheus
registry (``fedi/services/refresher.py:45-52``). Nothing rewinds them: not the
per-test transaction, not ``override_settings``, not the runner between tests.
So what is pinned here is the step one refresh adds, never a total — an absolute
reading would pass on its own and fail in a suite where anything else has
refreshed a reply, which several modules do.
"""

from unittest.mock import patch

from django.core.cache import cache
from django.test import TestCase
from django.utils import timezone

from fedi.models import FediRemoteState, FediReply
from fedi.services import refresher


class DummyResp:
    def __init__(self, headers=None):
        self.headers = headers or {}


class RefreshMetricsTests(TestCase):
    def setUp(self):
        cache.clear()

    def result_count(self, host: str, result: str) -> float:
        """Read a labelled result counter without bringing it into being."""
        # ``labels()`` creates the child on first call, so reading the "before"
        # naively would prime the metric and make every delta look like zero.
        if (host, result) not in refresher.REFRESH_RESULT._metrics:
            return 0
        return refresher.REFRESH_RESULT.labels(host=host, result=result)._value.get()

    def test_metrics_increment(self):
        ap_id = "https://host/obj"
        FediReply.objects.create(
            parent_note_id="https://host/n1",
            ap_id=ap_id,
            author_actor_id="https://remote/users/a",
            published=timezone.now(),
        )
        FediRemoteState.objects.create(ap_id=ap_id, kind=FediRemoteState.REPLY, host="host")

        def fake_get(url, etag=None, last_modified=None, timeout=10.0):
            return 304, None, DummyResp()

        http_3xx_before = refresher.HTTP_3XX._value.get()
        not_modified_before = self.result_count("host", "not_modified")

        with patch.object(refresher, "_http_get_ap", fake_get):
            refresher.refresh_reply(ap_id)

        self.assertEqual(refresher.HTTP_3XX._value.get(), http_3xx_before + 1)
        self.assertEqual(self.result_count("host", "not_modified"), not_modified_before + 1)

    def test_queue_gauge(self):
        FediRemoteState.objects.create(ap_id="https://h/obj", kind=FediRemoteState.REPLY, host="h")

        # Patched rather than rebound: ``_HOST_BUDGET`` is a module global that
        # every page render reads through :mod:`fedi.swr`, so a stand-in left
        # behind here would be a stand-in the rest of the suite inherits.
        with (
            patch.object(refresher, "_acquire_lock", lambda iri: True),
            patch.object(refresher._HOST_BUDGET, "consume", lambda host: (True, 0, 0)),
            patch.object(
                refresher,
                "refresh_reply",
                lambda iri, budget_remaining=None: {"ok": True, "not_modified": True},
            ),
        ):
            refresher.refresh_remote_batch(limit=10)

        # The depth is counted off the scheduling querysets before the first
        # fetch (``fedi/services/refresher.py:545``), so draining the queue does
        # not undo it. It stays a lower bound: rows written by a sibling test in
        # this class are counted too.
        self.assertGreaterEqual(refresher.QUEUE_DEPTH_GAUGE._value.get(), 1)
