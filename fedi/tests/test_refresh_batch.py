"""Asking a peer again is a cost it did not agree to, so the schedule is the contract."""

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
        # A refresh lock outlives its test by a minute, and a batch skips any IRI whose lock is
        # held.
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

        # One token a minute: the second entity on the host waits.
        # The stand-in takes ``budget_remaining`` like the real one.
        with (
            patch.object(refresher, "HOST_BUDGET", HostBudget(1, 60)),
            patch.object(refresher, "_acquire_lock", lambda iri: True),
            patch.object(refresher, "refresh_reply", self.only_recording(calls)),
        ):
            result = refresher.refresh_remote_batch(limit=10)

        self.assertEqual(len(calls), 1)
        self.assertEqual(result["throttled"], 1)

    def test_a_type_error_inside_a_refresh_does_not_dial_the_peer_again(self):
        FediRemoteState.objects.create(ap_id="https://h/one", kind=FediRemoteState.REPLY, host="h")
        calls = []

        def raising(iri, *, budget_remaining=None):
            calls.append(iri)
            raise TypeError("something inside went wrong")

        with (
            patch.object(refresher, "HOST_BUDGET", HostBudget(10, 60)),
            patch.object(refresher, "_acquire_lock", lambda iri: True),
            patch.object(refresher, "refresh_reply", raising),
            self.assertLogs("fedi.services.refresher", level="ERROR"),
        ):
            result = refresher.refresh_remote_batch(limit=10)

        self.assertEqual(calls, ["https://h/one"])
        self.assertEqual(result["errors"], 1)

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
