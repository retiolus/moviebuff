from __future__ import annotations

import hashlib
import random
import time
from collections.abc import Iterable

from django.conf import settings
from django.core.cache import cache
from django.utils import timezone

from fedi import remote_state
from fedi.models import FediRemoteState
from moviebuff.logs import log_evt

PER_REQUEST_LIMIT = getattr(settings, "FEDI_SWR_PER_REQUEST_LIMIT", 20)


def _is_locked(iri: str) -> bool:
    key = "fedi:lock:" + hashlib.sha1(iri.encode("utf-8")).hexdigest()
    return cache.get(key) is not None


def _has_budget(host: str) -> bool:
    from fedi.services import refresher

    key = f"fedi:hb:{host}"
    now = time.monotonic()
    tokens, last = cache.get(key, (refresher._HOST_BUDGET.capacity, now))
    tokens = min(
        refresher._HOST_BUDGET.capacity,
        tokens + (now - last) * refresher._HOST_BUDGET.rate,
    )
    return tokens >= 1


def _is_stale(state: FediRemoteState, now) -> bool:
    if state.next_retry_at and state.next_retry_at > now:
        return False
    ttl = state.stale_ttl_seconds
    if ttl and state.last_success_at:
        jitter = random.uniform(1.1, 1.2)
        expiry = state.last_success_at + timezone.timedelta(seconds=ttl * jitter)
        if expiry > now:
            return False
    return True


def schedule_revalidation(items: Iterable[tuple[str, str]]) -> None:
    """Schedule background refresh for stale remote entities.

    Parameters
    ----------
    items: iterable of ``(iri, kind)`` tuples
        Remote IRIs and their corresponding kind (actor/reply/note).
    """

    now = timezone.now()
    seen: set[str] = set()
    scheduled = 0
    for iri, kind in items:
        if iri in seen:
            continue
        seen.add(iri)
        if scheduled >= PER_REQUEST_LIMIT:
            log_evt("swr.schedule", iri=iri, reason="stale", dropped="limit")
            continue
        state = remote_state.get_or_create(iri, kind)
        if not _is_stale(state, now):
            continue
        if _is_locked(iri):
            log_evt("swr.schedule", iri=iri, reason="stale", dropped="lock")
            continue
        if not _has_budget(state.host):
            log_evt("swr.schedule", iri=iri, reason="stale", dropped="budget")
            continue
        state.next_retry_at = now
        state.save(update_fields=["next_retry_at", "updated_at"])
        scheduled += 1
        log_evt("swr.schedule", iri=iri, reason="stale")
