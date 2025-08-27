from __future__ import annotations

import hashlib
import json
from urllib.parse import urlparse
from datetime import timedelta

from django.conf import settings
from django.utils import timezone

from .models import FediRemoteState
from .utils import normalize_ap_id


def get_or_create(iri: str, kind: str) -> FediRemoteState:
    iri_norm = normalize_ap_id(iri)
    host = urlparse(iri_norm).hostname or ""
    state, _ = FediRemoteState.objects.get_or_create(
        ap_id=iri_norm, kind=kind, defaults={"host": host}
    )
    return state


def set_validators(
    state: FediRemoteState, *, etag: str | None = None, last_modified: str | None = None
) -> None:
    changed = False
    if etag is not None and state.etag != etag:
        state.etag = etag
        changed = True
    if last_modified is not None and state.last_modified != last_modified:
        state.last_modified = last_modified
        changed = True
    if changed:
        state.save(update_fields=["etag", "last_modified", "updated_at"])


def mark_success(
    state: FediRemoteState,
    *,
    now=None,
    fingerprint: str | None = None,
) -> None:
    now = now or timezone.now()
    state.last_checked_at = now
    state.last_success_at = now
    state.error_count = 0
    state.next_retry_at = None
    if fingerprint is not None:
        state.content_fingerprint = fingerprint
        state.save(
            update_fields=[
                "last_checked_at",
                "last_success_at",
                "error_count",
                "next_retry_at",
                "content_fingerprint",
                "updated_at",
            ]
        )
    else:
        state.save(
            update_fields=[
                "last_checked_at",
                "last_success_at",
                "error_count",
                "next_retry_at",
                "updated_at",
            ]
        )


BACKOFF_BASE = getattr(settings, "FEDI_REMOTE_BACKOFF_BASE", 60)
BACKOFF_MAX = getattr(settings, "FEDI_REMOTE_BACKOFF_MAX", 3600)


def mark_error(
    state: FediRemoteState, *, now=None, backoff_seconds: int | None = None
) -> None:
    """Record an error and schedule a retry with exponential backoff.

    If ``backoff_seconds`` is provided, it overrides the computed backoff
    (used for ``Retry-After`` handling). Otherwise the delay follows an
    exponential strategy: ``base * 2^error_count`` capped at ``max``.
    """

    now = now or timezone.now()
    state.last_checked_at = now
    state.error_count = (state.error_count or 0) + 1
    base = getattr(settings, "FEDI_REMOTE_BACKOFF_BASE", BACKOFF_BASE)
    max_backoff = getattr(settings, "FEDI_REMOTE_BACKOFF_MAX", BACKOFF_MAX)
    if backoff_seconds is None:
        delay = base * (2 ** state.error_count)
        if max_backoff:
            delay = min(delay, max_backoff)
    else:
        delay = backoff_seconds
    state.next_retry_at = now + timedelta(seconds=delay)
    state.save(
        update_fields=["last_checked_at", "error_count", "next_retry_at", "updated_at"]
    )
    return delay


def should_revalidate(state: FediRemoteState, now, policy: dict | None = None) -> bool:
    policy = policy or {}
    if state.next_retry_at and state.next_retry_at > now:
        return False
    ttl = policy.get("stale_ttl_seconds") or state.stale_ttl_seconds
    if ttl and state.last_success_at:
        if state.last_success_at + timedelta(seconds=ttl) > now:
            return False
    return True


def compute_fingerprint(data) -> str:
    try:
        return hashlib.sha256(
            json.dumps(data, sort_keys=True).encode("utf-8")
        ).hexdigest()
    except Exception:  # pragma: no cover
        return ""
