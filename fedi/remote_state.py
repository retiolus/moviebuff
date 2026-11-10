from __future__ import annotations

import hashlib
import json
from datetime import datetime, timedelta
from urllib.parse import urlparse

from django.conf import settings
from django.utils import timezone

from .models import FediRemoteState
from .utils import holds_unstorable_text, normalize_ap_id


def get_or_create(iri: str, kind: str) -> FediRemoteState:
    iri_norm = normalize_ap_id(iri)
    host = urlparse(iri_norm).hostname or ""
    state, _ = FediRemoteState.objects.get_or_create(
        ap_id=iri_norm, kind=kind, defaults={"host": host}
    )
    return state


def _keepable(validator: str | None, field: str) -> bool:
    """Whether a peer's header fits the column it would be asked back from."""
    return (
        validator is not None
        and len(validator) <= FediRemoteState._meta.get_field(field).max_length
        and not holds_unstorable_text(validator)
    )


def set_validators(
    state: FediRemoteState, *, etag: str | None = None, last_modified: str | None = None
) -> None:
    changed = False
    if _keepable(etag, "etag") and state.etag != etag:
        state.etag = etag
        changed = True
    if _keepable(last_modified, "last_modified") and state.last_modified != last_modified:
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
    # Read again: whatever refused it before has stopped refusing.
    state.refused_since = state.last_refused_at = None
    state.refusals = 0
    fields = [
        "last_checked_at",
        "last_success_at",
        "error_count",
        "next_retry_at",
        "refused_since",
        "refusals",
        "last_refused_at",
        "updated_at",
    ]
    if fingerprint is not None:
        state.content_fingerprint = fingerprint
        fields.append("content_fingerprint")
    state.save(update_fields=fields)


# A copy read as a member and refused to them is taken for gone only after this
# many refusals, a day apart at least, the first of them this long ago.
REFUSALS_BEFORE_GONE = 3
REFUSAL_SPACING = timedelta(days=1)
REFUSED_FOR = timedelta(days=7)


def count_refusal(state: FediRemoteState, *, now: datetime | None = None) -> bool:
    """Record that a copy read as a member was refused to them, and say whether it is gone.

    A server answers the same for a post deleted and for one no longer shown to
    that reader, so one refusal proves nothing: it is gone once it has been
    refused ``REFUSALS_BEFORE_GONE`` times, counted at most once a day so that
    an evening of page views counts once, over ``REFUSED_FOR`` at least.
    """
    now = now or timezone.now()
    if state.refused_since is None:
        state.refused_since = state.last_refused_at = now
        state.refusals = 1
    elif now - state.last_refused_at >= REFUSAL_SPACING:
        state.last_refused_at = now
        state.refusals += 1
    state.last_checked_at = now
    state.error_count = 0
    state.next_retry_at = None
    state.save(
        update_fields=[
            "refused_since",
            "refusals",
            "last_refused_at",
            "last_checked_at",
            "error_count",
            "next_retry_at",
            "updated_at",
        ]
    )
    return state.refusals >= REFUSALS_BEFORE_GONE and now - state.refused_since >= REFUSED_FOR


BACKOFF_BASE = getattr(settings, "FEDI_REMOTE_BACKOFF_BASE", 60)
BACKOFF_MAX = getattr(settings, "FEDI_REMOTE_BACKOFF_MAX", 3600)
# The furthest off a read can be put, whatever a peer's Retry-After says.
BACKOFF_ASKED_MAX = 24 * 60 * 60


def mark_error(state: FediRemoteState, *, now=None, backoff_seconds: int | None = None) -> int:
    """Record an error, schedule a retry with exponential backoff, and return the delay.

    If ``backoff_seconds`` is provided, it overrides the computed backoff
    (used for ``Retry-After`` handling), up to ``BACKOFF_ASKED_MAX``; one that
    is not ahead of now is not obeyed. Otherwise the delay follows an
    exponential strategy: ``base * 2^error_count`` capped at ``max``.
    """

    now = now or timezone.now()
    state.last_checked_at = now
    state.error_count = (state.error_count or 0) + 1
    base = getattr(settings, "FEDI_REMOTE_BACKOFF_BASE", BACKOFF_BASE)
    max_backoff = getattr(settings, "FEDI_REMOTE_BACKOFF_MAX", BACKOFF_MAX)
    if backoff_seconds is None or backoff_seconds <= 0:
        delay = base * (2**state.error_count)
        if max_backoff:
            delay = min(delay, max_backoff)
    else:
        delay = min(backoff_seconds, BACKOFF_ASKED_MAX)
    state.next_retry_at = now + timedelta(seconds=delay)
    state.save(update_fields=["last_checked_at", "error_count", "next_retry_at", "updated_at"])
    return delay


def compute_fingerprint(data) -> str:
    try:
        return hashlib.sha256(json.dumps(data, sort_keys=True).encode("utf-8")).hexdigest()
    except Exception:  # pragma: no cover
        return ""
