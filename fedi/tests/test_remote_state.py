import importlib
from datetime import timedelta

import pytest
from django.utils import timezone
from django.contrib.auth import get_user_model

from fedi import remote_state
from fedi.models import (
    FediActor,
    FediFollower,
    FediReply,
    FediRemoteState,
)
from fedi.services import refresher
from fedi.utils import normalize_ap_id


@pytest.mark.django_db
def test_get_or_create_normalizes():
    iri = "https://EXAMPLE.com/foo/"
    state = remote_state.get_or_create(iri, FediRemoteState.NOTE)
    assert state.ap_id == "https://example.com/foo"
    assert state.host == "example.com"


@pytest.mark.django_db
def test_backfill_creates_states(settings):
    User = get_user_model()
    user = User.objects.create_user(username="bob", password="pwd")
    actor = FediActor.objects.create(
        user=user,
        actor_id="https://example.com/users/bob",
        inbox_url="https://example.com/inbox",
        outbox_url="https://example.com/outbox",
        followers_url="https://example.com/followers",
        following_url="https://example.com/following",
    )
    reply = FediReply.objects.create(
        parent_note_id="https://example.com/notes/1",
        ap_id="https://remote.example/notes/1",
        author_actor_id="https://remote.example/users/a",
        published=timezone.now(),
    )
    FediFollower.objects.create(
        actor=actor,
        remote_actor_id="https://remote.example/users/a",
        inbox="https://remote.example/inbox",
    )

    m = importlib.import_module("fedi.migrations.0011_backfill_remote_state")
    m.backfill(importlib.import_module("django.apps").apps, None)

    assert FediRemoteState.objects.filter(
        ap_id=normalize_ap_id(reply.ap_id), kind="reply"
    ).exists()
    assert FediRemoteState.objects.filter(
        ap_id=normalize_ap_id("https://remote.example/users/a"), kind="actor"
    ).exists()


class DummyResp:
    def __init__(self, headers=None):
        self.headers = headers or {}


def _fake_get(status, data=None, headers=None):
    def inner(url, etag=None, last_modified=None, timeout=10.0):
        return status, data, DummyResp(headers or {})
    return inner


@pytest.mark.django_db
def test_refresh_reply_transitions(monkeypatch):
    reply = FediReply.objects.create(
        parent_note_id="https://example.com/notes/1",
        ap_id="https://remote.example/notes/42",
        author_actor_id="https://remote.example/users/a",
        published=timezone.now() - timedelta(days=1),
    )

    # 200
    data = {"content": "<p>hi</p>"}
    headers = {"ETag": "W/\"1\"", "Last-Modified": "Mon, 01 Jan 2024 00:00:00 GMT"}
    monkeypatch.setattr(refresher, "_http_get_ap", _fake_get(200, data, headers))
    res = refresher.refresh_reply(reply.ap_id)
    assert res["ok"] and res["updated"]
    state = FediRemoteState.objects.get(ap_id=normalize_ap_id(reply.ap_id), kind="reply")
    assert state.etag == "W/\"1\""
    assert state.last_modified == "Mon, 01 Jan 2024 00:00:00 GMT"
    assert state.content_fingerprint

    # 304
    prev_checked = state.last_checked_at
    monkeypatch.setattr(refresher, "_http_get_ap", _fake_get(304, None, {}))
    refresher.refresh_reply(reply.ap_id)
    state.refresh_from_db()
    assert state.last_checked_at > prev_checked

    # 404
    monkeypatch.setattr(refresher, "_http_get_ap", _fake_get(404, None, {}))
    refresher.refresh_reply(reply.ap_id)
    state.refresh_from_db()
    assert state.error_count == 0
    assert reply.__class__.objects.get(pk=reply.pk).deleted_at is not None

    # 410
    reply2 = FediReply.objects.create(
        parent_note_id="https://example.com/notes/2",
        ap_id="https://remote.example/notes/43",
        author_actor_id="https://remote.example/users/a",
        published=timezone.now() - timedelta(days=1),
    )
    monkeypatch.setattr(refresher, "_http_get_ap", _fake_get(410, None, {}))
    refresher.refresh_reply(reply2.ap_id)
    state2 = FediRemoteState.objects.get(ap_id=normalize_ap_id(reply2.ap_id), kind="reply")
    assert reply2.__class__.objects.get(pk=reply2.pk).deleted_at is not None
    assert state2.error_count == 0
