import json
from datetime import timedelta

import pytest
from django.utils import timezone
from django.core.cache import cache
from django.test import override_settings

from fedi.models import FediRemoteState, FediReply
from fedi import remote_state
from fedi.services import refresher


class DummyResp:
    def __init__(self, headers=None):
        self.headers = headers or {}


@override_settings(FEDI_REMOTE_BACKOFF_BASE=10, FEDI_REMOTE_BACKOFF_MAX=1000)
@pytest.mark.django_db
def test_backoff_exponential():
    cache.clear()
    state = FediRemoteState.objects.create(ap_id="https://a", kind="reply", host="a")
    now = timezone.now()
    remote_state.mark_error(state, now=now)
    first = (state.next_retry_at - now).total_seconds()
    assert first == 20  # 10 * 2^1
    remote_state.mark_error(state, now=now)
    second = (state.next_retry_at - now).total_seconds()
    assert second == 40  # 10 * 2^2


@pytest.mark.django_db
def test_retry_after(monkeypatch):
    cache.clear()
    ap_id = "https://example.com/r1"
    FediReply.objects.create(
        parent_note_id="https://example.com/n1",
        ap_id=ap_id,
        author_actor_id="https://remote/users/a",
        published=timezone.now(),
    )
    state = FediRemoteState.objects.create(ap_id=ap_id, kind="reply", host="example.com")

    def fake_get(url, etag=None, last_modified=None, timeout=10.0):
        return 429, None, DummyResp({"Retry-After": "120"})

    monkeypatch.setattr(refresher, "_http_get_ap", fake_get)
    res = refresher.refresh_reply(state.ap_id)
    assert not res["ok"]
    state.refresh_from_db()
    delta = (state.next_retry_at - timezone.now()).total_seconds()
    assert 110 <= delta <= 130


@pytest.mark.django_db
def test_token_bucket(monkeypatch):
    cache.clear()
    refresher._HOST_BUDGET = refresher.HostBudget(1, 60)
    monkeypatch.setattr(refresher, "_acquire_lock", lambda iri: True)
    calls = []
    monkeypatch.setattr(refresher, "refresh_reply", lambda iri: calls.append(iri) or {"ok": True})
    for i in range(2):
        FediRemoteState.objects.create(ap_id=f"https://host/obj{i}", kind="reply", host="host")
    res = refresher.refresh_remote_batch(limit=10)
    assert len(calls) == 1
    assert res["throttled"] == 1


@pytest.mark.django_db
def test_priority_order(monkeypatch):
    cache.clear()
    refresher._HOST_BUDGET = refresher.HostBudget(10, 60)
    monkeypatch.setattr(refresher, "_acquire_lock", lambda iri: True)
    order = []
    monkeypatch.setattr(refresher, "refresh_reply", lambda iri: order.append(iri) or {"ok": True})
    now = timezone.now()
    FediRemoteState.objects.create(
        ap_id="https://h/err", kind="reply", host="h", next_retry_at=now - timedelta(seconds=10)
    )
    FediRemoteState.objects.create(ap_id="https://h/new", kind="reply", host="h")
    FediRemoteState.objects.create(
        ap_id="https://h/stale", kind="reply", host="h", last_checked_at=now - timedelta(days=40)
    )
    refresher.refresh_remote_batch(limit=2, hard_ttl_days=30)
    assert order == ["https://h/err", "https://h/new"]


def test_locks(monkeypatch):
    cache.clear()
    key = "https://ex.com/a"
    assert refresher._acquire_lock(key)
    assert not refresher._acquire_lock(key)
