import hashlib
import time

import pytest
from django.core.cache import cache
from django.utils import timezone

from fedi.models import FediRemoteState
from fedi.swr import schedule_revalidation, PER_REQUEST_LIMIT


@pytest.mark.django_db
def test_schedule_revalidation_limit_dedup_budget_lock(monkeypatch):
    cache.clear()
    calls = []
    monkeypatch.setattr("fedi.swr.log_evt", lambda *a, **k: calls.append((a, k)))
    now = timezone.now()
    items = []
    for i in range(25):
        iri = f"https://h{i}.ex/obj{i}"
        FediRemoteState.objects.create(
            ap_id=iri,
            kind=FediRemoteState.REPLY,
            host=f"h{i}.ex",
            last_success_at=now - timezone.timedelta(days=2),
            stale_ttl_seconds=1,
        )
        items.append((iri, FediRemoteState.REPLY))
    # duplicate
    items.append((items[0][0], FediRemoteState.REPLY))
    # lock second
    key_lock = "fedi:lock:" + hashlib.sha1(items[1][0].encode("utf-8")).hexdigest()
    cache.set(key_lock, 1, 60)
    # budget exhausted for third
    host_budget_key = f"fedi:hb:h2.ex"
    cache.set(host_budget_key, (0, time.monotonic()), timeout=60)

    schedule_revalidation(items)

    scheduled = FediRemoteState.objects.filter(next_retry_at__isnull=False)
    assert scheduled.count() == PER_REQUEST_LIMIT
    assert FediRemoteState.objects.get(ap_id=items[1][0]).next_retry_at is None
    assert FediRemoteState.objects.get(ap_id=items[2][0]).next_retry_at is None
    assert any(args[0] == "swr.schedule" for args, _ in calls)
