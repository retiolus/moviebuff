from __future__ import annotations

import hashlib
import random
from collections.abc import Iterable

from django.conf import settings
from django.core.cache import cache
from django.utils import timezone

from fedi import remote_state
from fedi.audience import PUBLIC_AUDIENCE
from fedi.models import FediRemoteList, FediRemoteState
from fedi.services.host_budget import HOST_BUDGET
from fedi.services.remote_lists import LIST_CHECK_EVERY, followed_here
from moviebuff.logs import log_evt

PER_REQUEST_LIMIT = getattr(settings, "FEDI_SWR_PER_REQUEST_LIMIT", 20)

# How often marking things due may set off a sweep. Every visitor to a page
# marks what it draws, and without a window between them a busy note would
# queue one sweep per reader for work a single sweep already covers.
SWEEP_EVERY_SECONDS = getattr(settings, "FEDI_SWR_SWEEP_SECONDS", 30)


def _is_locked(iri: str) -> bool:
    key = "fedi:lock:" + hashlib.sha1(iri.encode("utf-8")).hexdigest()
    return cache.get(key) is not None


def _has_budget(host: str) -> bool:
    return HOST_BUDGET.has_room(host)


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
    if scheduled:
        _sweep_soon()


# The longest address a remote copy's state can hold.
_STATE_ID_MAX = FediRemoteState._meta.get_field("ap_id").max_length


def schedule_list_checks(lists: Iterable[FediRemoteList]) -> None:
    """Have a worker ask after the peers' lists drawn here whose author nobody here follows.

    No ``Delete`` of theirs reaches this server, so a list they took down or
    narrowed is otherwise drawn as it was for good — see
    :func:`fedi.services.refresher.refresh_list_note`. Each is asked about once
    every ``LIST_CHECK_EVERY`` at most, whatever it was answered, and only a
    public one: the rest are refused to this server whether they stand or not.
    """
    rows = [
        row
        for row in lists
        if row.audience == PUBLIC_AUDIENCE and len(row.note_id) <= _STATE_ID_MAX
    ]
    if not rows:
        return
    followed = followed_here({row.remote_actor_id for row in rows})
    unfollowed = [row.note_id for row in rows if row.remote_actor_id not in followed]
    if not unfollowed:
        return
    asked = set(
        FediRemoteState.objects.filter(
            kind=FediRemoteState.NOTE,
            ap_id__in=unfollowed,
            last_checked_at__gt=timezone.now() - LIST_CHECK_EVERY,
        ).values_list("ap_id", flat=True)
    )
    schedule_revalidation(
        (note_id, FediRemoteState.NOTE) for note_id in unfollowed if note_id not in asked
    )


def revalidate_now(state_ids: list[int]) -> bool:
    """Have a worker read these copies again now, rather than when they fall due.

    For somebody looking at a row that has failed for a week: its backoff would
    otherwise put the next attempt further off with every failure. The worker
    reads exactly these rows, so a backlog of others already due cannot take
    their place, under the same per-row lock and host budget as any other
    refresh: a row read in the last minute is not read twice, and a host's
    rows past its budget wait for it. Answers whether the work reached the
    queue, which is all that tells the person who asked that anything will
    happen.
    """
    from fedi.tasks import _queue, refresh_remote_states

    if not state_ids:
        return True
    queued = _queue(refresh_remote_states, state_ids)
    if queued:
        log_evt("swr.revalidate.asked", count=len(state_ids))
    return queued


def _sweep_soon() -> None:
    """Hand the reading itself to a worker, at most once a window.

    Marking something due writes a date on a row and nothing else: what turns
    that into a fetch is :func:`fedi.tasks.refresh_due_remotes`, and until it is
    asked for, nothing asks. A page must not do the fetching — it would wait on
    a server that may be down, to show what it already holds — so it asks for it
    and renders what it has, which is the whole of stale-while-revalidate.
    """
    from fedi.tasks import _queue, refresh_due_remotes

    # Whoever gets the key does the asking; everyone else in the window is
    # covered by the sweep they set off.
    if not cache.add("fedi:swr:sweep", 1, timeout=SWEEP_EVERY_SECONDS):
        return
    _queue(refresh_due_remotes)
    log_evt("swr.sweep.queued")
