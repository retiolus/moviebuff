import pytest
from django.utils import timezone

from fedi.models import FediRemoteState, FediReply
from fedi.services import refresher


class DummyResp:
    def __init__(self, headers=None):
        self.headers = headers or {}


@pytest.mark.django_db
def test_metrics_increment(monkeypatch):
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

    monkeypatch.setattr(refresher, "_http_get_ap", fake_get)
    c_before = refresher.HTTP_3XX._value.get()
    m_before = (
        refresher.REFRESH_RESULT.labels(host="host", result="not_modified")._value.get()
        if ("host", "not_modified") in refresher.REFRESH_RESULT._metrics
        else 0
    )
    refresher.refresh_reply(ap_id)
    assert refresher.HTTP_3XX._value.get() == c_before + 1
    assert (
        refresher.REFRESH_RESULT.labels(host="host", result="not_modified")._value.get()
        == m_before + 1
    )


@pytest.mark.django_db
def test_queue_gauge(monkeypatch):
    monkeypatch.setattr(refresher, "_acquire_lock", lambda iri: True)
    monkeypatch.setattr(refresher._HOST_BUDGET, "consume", lambda host: (True, 0, 0))
    monkeypatch.setattr(
        refresher,
        "refresh_reply",
        lambda iri, budget_remaining=None: {"ok": True, "not_modified": True},
    )
    FediRemoteState.objects.create(ap_id="https://h/obj", kind=FediRemoteState.REPLY, host="h")
    refresher.refresh_remote_batch(limit=10)
    assert refresher.QUEUE_DEPTH_GAUGE._value.get() >= 1
