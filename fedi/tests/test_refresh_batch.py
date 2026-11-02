"""Asking a peer again is a cost it did not agree to, so the schedule is the contract.

Every remote thing this server keeps is read a second time eventually, and four
rules decide when: an error pushes the next attempt out exponentially, a
``Retry-After`` is obeyed as given rather than folded into that ladder, a host
gets a fixed number of fetches per window whatever has fallen due, and an IRI
already being fetched is left to whoever holds its lock.

Order matters as much as rate. With fewer slots than candidates, an overdue
retry and something never read at all go before a reply that is merely old —
otherwise a large shelf of old content starves the two queues that actually
carry news.

The per-host budget is one shared instance (``fedi.services.host_budget.HOST_BUDGET``)
read live by :func:`fedi.swr._has_budget` on every page that draws remote content,
so a test shrinking it patches rather than rebinds it: a budget left behind here
is a budget every later test inherits.
"""

from datetime import timedelta
from unittest.mock import patch

from django.core.cache import cache
from django.test import TestCase, override_settings
from django.utils import timezone

from fedi import remote_state
from fedi.models import FediRemoteState, FediReply
from fedi.services import refresher
from fedi.services.host_budget import HostBudget


class DummyResp:
    def __init__(self, headers=None):
        self.headers = headers or {}


@override_settings(FEDI_REMOTE_BACKOFF_BASE=10, FEDI_REMOTE_BACKOFF_MAX=1000)
class BackoffTests(TestCase):
    def setUp(self):
        cache.clear()

    def test_backoff_exponential(self):
        state = FediRemoteState.objects.create(
            ap_id="https://a", kind=FediRemoteState.REPLY, host="a"
        )
        now = timezone.now()

        remote_state.mark_error(state, now=now)
        first = (state.next_retry_at - now).total_seconds()
        remote_state.mark_error(state, now=now)
        second = (state.next_retry_at - now).total_seconds()

        self.assertEqual(first, 20)  # 10 * 2^1
        self.assertEqual(second, 40)  # 10 * 2^2


class RefreshBatchTests(TestCase):
    def setUp(self):
        cache.clear()
        # A refresh lock outlives its test by a minute of TTL, and a batch skips
        # any IRI whose lock is held — including one a neighbour left behind.
        self.addCleanup(cache.clear)

    def only_recording(self, seen):
        """Stand in for ``refresh_reply``, writing down each IRI instead of dialling it."""

        def refresh(iri, *, budget_remaining=None):
            seen.append(iri)
            return {"ok": True}

        return refresh

    def test_retry_after(self):
        ap_id = "https://example.com/r1"
        FediReply.objects.create(
            parent_note_id="https://example.com/n1",
            ap_id=ap_id,
            author_actor_id="https://remote/users/a",
            published=timezone.now(),
        )
        state = FediRemoteState.objects.create(
            ap_id=ap_id, kind=FediRemoteState.REPLY, host="example.com"
        )

        def fake_get(url, etag=None, last_modified=None, timeout=10.0, signer=None):
            return 429, None, DummyResp({"Retry-After": "120"})

        with patch.object(refresher, "_http_get_ap", fake_get):
            result = refresher.refresh_reply(ap_id)

        self.assertFalse(result["ok"])
        state.refresh_from_db()
        # The header is taken at its word: 120 seconds, not the exponential
        # delay a first error would otherwise have earned.
        delta = (state.next_retry_at - timezone.now()).total_seconds()
        self.assertGreaterEqual(delta, 110)
        self.assertLessEqual(delta, 130)

    def test_token_bucket(self):
        for i in range(2):
            FediRemoteState.objects.create(
                ap_id=f"https://host/obj{i}", kind=FediRemoteState.REPLY, host="host"
            )
        calls = []

        # One token a minute, so the second entity on that host waits its turn
        # however much has fallen due. The stand-in takes ``budget_remaining``
        # because the real one does: a double that refuses it used to be caught
        # and called again without it, which is how a batch came to dial twice
        # for any error raised inside a refresh.
        with (
            patch.object(refresher, "HOST_BUDGET", HostBudget(1, 60)),
            patch.object(refresher, "_acquire_lock", lambda iri: True),
            patch.object(refresher, "refresh_reply", self.only_recording(calls)),
        ):
            result = refresher.refresh_remote_batch(limit=10)

        self.assertEqual(len(calls), 1)
        self.assertEqual(result["throttled"], 1)

    def test_a_type_error_inside_a_refresh_does_not_dial_the_peer_again(self):
        """A batch offers the budget once, and an error from the body is not a retry.

        What stood here caught ``TypeError`` around the call and dialled again
        without the budget — for a signature that does not take it. Both of them
        do, so the only error that could ever reach it came from *inside* the
        refresh, and the answer to that was a second fetch the peer had not
        agreed to, with the error swallowed.
        """
        FediRemoteState.objects.create(ap_id="https://h/one", kind=FediRemoteState.REPLY, host="h")
        calls = []

        def raising(iri, *, budget_remaining=None):
            calls.append(iri)
            raise TypeError("something inside went wrong")

        with (
            patch.object(refresher, "HOST_BUDGET", HostBudget(10, 60)),
            patch.object(refresher, "_acquire_lock", lambda iri: True),
            patch.object(refresher, "refresh_reply", raising),
        ):
            with self.assertRaises(TypeError):
                refresher.refresh_remote_batch(limit=10)

        self.assertEqual(calls, ["https://h/one"])

    def test_priority_order(self):
        now = timezone.now()
        FediRemoteState.objects.create(
            ap_id="https://h/err",
            kind=FediRemoteState.REPLY,
            host="h",
            next_retry_at=now - timedelta(seconds=10),
        )
        FediRemoteState.objects.create(ap_id="https://h/new", kind=FediRemoteState.REPLY, host="h")
        FediRemoteState.objects.create(
            ap_id="https://h/stale",
            kind=FediRemoteState.REPLY,
            host="h",
            last_checked_at=now - timedelta(days=40),
        )
        order = []

        with (
            patch.object(refresher, "HOST_BUDGET", HostBudget(10, 60)),
            patch.object(refresher, "_acquire_lock", lambda iri: True),
            patch.object(refresher, "refresh_reply", self.only_recording(order)),
        ):
            refresher.refresh_remote_batch(limit=2, hard_ttl_days=30)

        # Two slots for three candidates: the overdue retry and the thing never
        # read go first, and the merely old reply waits for the next run.
        self.assertEqual(order, ["https://h/err", "https://h/new"])

    def test_a_second_reader_does_not_get_the_same_lock(self):
        key = "https://ex.com/a"

        self.assertTrue(refresher._acquire_lock(key))
        self.assertFalse(refresher._acquire_lock(key))
