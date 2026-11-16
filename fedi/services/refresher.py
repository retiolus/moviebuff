# ============================================================================
# File: fedi/services/refresher.py
# Purpose: on-demand + batch refresh of remote ActivityPub entities (actors,
#          notes/replies) to reconcile edits and deletions that we may have
#          missed when our server was down or delivery failed.
# ----------------------------------------------------------------------------
from __future__ import annotations

import hashlib
import json
import logging
import time
from typing import TypedDict

import requests
from django.conf import settings
from django.core.cache import cache
from django.utils import timezone

from fedi import remote_state
from fedi.audience import PUBLIC_AUDIENCE, as_fetched, carrying_addressing
from fedi.models import (
    FediFollower,
    FediFollowing,
    FediRemoteActivity,
    FediRemoteList,
    FediRemoteState,
    FediReply,
)
from fedi.services.domains import is_suspended
from fedi.services.host_budget import HOST_BUDGET
from fedi.services.profiles import refresh_follower_records
from fedi.services.readers import reading_again
from fedi.services.remote_lists import LIST_CHECK_EVERY, followed_here, forget_carried_list
from fedi.services.remote_sync import record_remote_activity, remember_actor
from fedi.services.replies import forget_notifications_of
from fedi.sse import broadcast
from fedi.utils import (
    FETCH_BODY_SECONDS,
    FETCH_MAX_BYTES,
    checked_addresses,
    holds_unstorable_text,
    normalize_ap_id,
    peer_moment,
    read_capped,
    signed_get,
)
from fedi.views import _sanitize_html
from moviebuff.logs import log_evt

logger = logging.getLogger(__name__)

AcceptHeader = (
    'application/ld+json; profile="https://www.w3.org/ns/activitystreams"'
    ", application/activity+json; q=0.9"
)


class FetchResult(TypedDict, total=False):
    ok: bool
    status: int
    reason: str
    updated: bool
    deleted: bool
    not_modified: bool


LOCK_TTL = getattr(settings, "FEDI_REFRESH_LOCK_TTL", 60)
_LIST_CHECK_SECONDS = int(LIST_CHECK_EVERY.total_seconds())


def _lock_key(iri: str) -> str:
    return "fedi:lock:" + hashlib.sha1(iri.encode("utf-8")).hexdigest()


def _acquire_lock(iri: str, ttl: int = LOCK_TTL) -> bool:
    return cache.add(_lock_key(iri), 1, ttl)


def _http_get_ap(
    url: str,
    *,
    etag: str | None = None,
    last_modified: str | None = None,
    timeout: float = 10.0,
    signer=None,
) -> tuple[int, dict | None, requests.Response | None]:
    """GET an ActivityPub object. Returns (status, json_or_none, response).

    Uses cached ETag/Last-Modified if provided. Does **not** raise.

    The address is judged again here, and dialled as judged. These IRIs were
    checked on the day they arrived, and this reads them back weeks later: a name
    is only public at the moment somebody looks, and the refresher is the one
    caller that looks a second time.

    Read as every other peer's document is: streamed, capped as it is decoded,
    and the whole exchange over within ``timeout`` and ``FETCH_BODY_SECONDS``.
    A body past the cap is no document, and neither is one holding text no
    database here can store.
    """
    headers = {
        "Accept": AcceptHeader,
        "User-Agent": settings.ACTIVITYPUB_USER_AGENT,
    }
    if etag:
        headers["If-None-Match"] = etag
    if last_modified:
        headers["If-Modified-Since"] = last_modified

    addresses = checked_addresses(url)
    if not addresses:
        log_evt("refresh.http.refused", level="WARNING", target_url=url)
        return 0, None, None

    try:
        resp = signed_get(
            url,
            headers=headers,
            timeout=timeout,
            addresses=addresses,
            signer=signer,
            stream=True,
            within=timeout + FETCH_BODY_SECONDS,
        )
        try:
            answered = 200 <= resp.status_code < 300
            body = b""
            if answered:
                body = read_capped(resp, FETCH_MAX_BYTES, seconds=FETCH_BODY_SECONDS)
        finally:
            resp.close()
    except Exception as exc:
        log_evt(
            "refresh.http.error",
            level="WARNING",
            target_url=url,
            error_class=exc.__class__.__name__,
            error_msg=str(exc),
        )
        return 0, None, None
    if not answered:
        return resp.status_code, None, resp
    if len(body) > FETCH_MAX_BYTES:
        log_evt("refresh.http.too_large", level="WARNING", target_url=url)
        return resp.status_code, None, resp
    try:
        data = json.loads(body)
    except (ValueError, RecursionError):
        # Nested deeper than the parser recurses, a body raises RecursionError.
        log_evt("refresh.http.unreadable", level="WARNING", target_url=url)
        data = None
    if holds_unstorable_text(data):
        log_evt("refresh.http.unstorable", level="WARNING", target_url=url)
        data = None
    return resp.status_code, data, resp


# ------------------------------
# Reply refresh
# ------------------------------


def refresh_reply(iri: str, *, budget_remaining: float | None = None) -> FetchResult:
    """Refresh a remote Note/Reply by its IRI (ActivityPub object id).

    - Detects 404/410/Tombstone and soft-deletes locally.
    - Detects edits via "updated" or content changes; keeps last version snapshot.
    - Stores ETag/Last-Modified in FediRemoteState for incremental re-fetch.
    """
    iri = normalize_ap_id(iri)
    try:
        reply = FediReply.objects.get(ap_id=iri)
    except FediReply.DoesNotExist:
        return {"ok": False, "status": 404, "reason": "local-not-found"}
    # A withdrawn or emptied answer is not asked again, nor anything of an account
    # this server stopped dealing with: its words would come back.
    readable, member = (
        (False, None)
        if reply.deleted_at is not None or is_suspended(reply.author_actor_id)
        else reading_again(reply)
    )
    if not readable:
        # Nothing to ask, so nothing left scheduled to ask it.
        FediRemoteState.objects.filter(ap_id=iri, kind=FediRemoteState.REPLY).delete()
        return {"ok": True, "status": 0, "reason": "not-refetchable"}

    state = remote_state.get_or_create(iri, FediRemoteState.REPLY)
    etag = state.etag or None
    lastmod = state.last_modified or None

    log_evt(
        "reply.refresh.start",
        reply_id=iri,
        host=state.host,
        kind=state.kind,
        has_etag=bool(etag),
        has_lastmod=bool(lastmod),
        budget_remaining=budget_remaining,
    )
    t0 = time.monotonic()
    status, data, resp = _http_get_ap(iri, etag=etag, last_modified=lastmod, signer=member)

    elapsed_ms = int((time.monotonic() - t0) * 1000)
    now = timezone.now()

    # Not modified fast-path
    if status == 304:
        remote_state.mark_success(state, now=now)
        log_evt(
            "reply.refresh.result",
            reply_id=iri,
            host=state.host,
            kind=state.kind,
            status=status,
            not_modified=True,
            elapsed_ms=elapsed_ms,
            budget_remaining=budget_remaining,
        )
        return {"ok": True, "status": status, "not_modified": True}

    refused = member is not None and status in (401, 403, 404)
    if refused and not remote_state.count_refusal(state, now=now):
        # Refused to the member it was read as. A server says the same of an
        # answer deleted and of one no longer shown to them — they stopped
        # following, or it was narrowed past them — so the copy stays until it
        # has been refused long enough, or a 410 or a Tombstone says it is gone.
        log_evt("reply.refresh.withheld", reply_id=iri, host=state.host, status=status)
        return {"ok": True, "status": status, "reason": "withheld"}

    # Remote gone
    if refused or status in (404, 410):
        if not reply.deleted_at:
            reply.deleted_at = now
            reply.save(update_fields=["deleted_at"])
            forget_notifications_of(iri)
        remote_state.mark_success(state, now=now)
        log_evt(
            "reply.refresh.deleted",
            reply_id=iri,
            host=state.host,
            kind=state.kind,
            status=status,
            elapsed_ms=elapsed_ms,
            budget_remaining=budget_remaining,
        )
        if getattr(settings, "FEDI_PUSH_UPDATES_ENABLED", False):
            broadcast({"iri": iri, "kind": "reply", "event": "deleted"})
        return {"ok": True, "status": status, "deleted": True}

    if status == 429:
        retry = 0
        if resp is not None:
            ra = resp.headers.get("Retry-After")
            if ra:
                try:
                    retry = int(ra)
                except ValueError:
                    retry = 0
        delay = remote_state.mark_error(state, now=now, backoff_seconds=retry or None)
        log_evt(
            "reply.refresh.result",
            reply_id=iri,
            host=state.host,
            kind=state.kind,
            status=status,
            ok=False,
            retry_after=retry,
            elapsed_ms=elapsed_ms,
            backoff_seconds=delay,
            budget_remaining=budget_remaining,
        )
        return {"ok": False, "status": status, "reason": "rate-limited"}

    # Words that are no text are no post, and the copy held is better than none.
    if isinstance(data, dict) and not isinstance(data.get("content") or "", str):
        data = None

    # Other errors
    if not (200 <= status < 300) or data is None:
        delay = remote_state.mark_error(state, now=now)
        log_evt(
            "reply.refresh.result",
            reply_id=iri,
            host=state.host,
            kind=state.kind,
            status=status,
            ok=False,
            elapsed_ms=elapsed_ms,
            backoff_seconds=delay,
            budget_remaining=budget_remaining,
        )
        return {"ok": False, "status": status, "reason": "http-error"}

    # Cache validators for next time
    if resp is not None:
        remote_state.set_validators(
            state,
            etag=resp.headers.get("ETag"),
            last_modified=resp.headers.get("Last-Modified"),
        )

    # Tombstone
    if isinstance(data, dict) and data.get("type") == "Tombstone":
        if not reply.deleted_at:
            reply.deleted_at = now
            reply.save(update_fields=["deleted_at"])
            forget_notifications_of(iri)
        remote_state.mark_success(state, now=now)
        log_evt(
            "reply.refresh.tombstone",
            reply_id=iri,
            host=state.host,
            kind=state.kind,
            status=status,
            elapsed_ms=elapsed_ms,
            budget_remaining=budget_remaining,
        )
        return {"ok": True, "status": status, "deleted": True}

    # Parse fields we care about
    new_html = _sanitize_html(data.get("content", "")) if isinstance(data, dict) else ""
    updated_remote = peer_moment(data.get("updated")) if isinstance(data, dict) else None

    # Decide if changed
    changed = False
    # Prefer explicit "updated" when available
    if updated_remote and (reply.updated_remote is None or updated_remote > reply.updated_remote):
        changed = True
    # Otherwise diff content, the peer's as well as what it draws as: the same words can
    # draw differently under this server's own limits, and that is nobody's edit.
    elif new_html and new_html != reply.content_html:
        held = reply.raw.get("content") if isinstance(reply.raw, dict) else None
        changed = held is None or held != data.get("content")

    if changed:
        # Keep last version snapshot
        prev_raw = reply.raw or {}
        reply.raw_last_update = prev_raw
        # A note naming nobody is addressed as it was held: by the activity that
        # delivered it, or to the member it was sent to blind. Read bare, an
        # answer for a few would come back from its server as one for everyone.
        reply.raw = carrying_addressing(prev_raw, data)
        reply.content_html = new_html
        if updated_remote:
            reply.updated_remote = updated_remote
        reply.edit_count = (reply.edit_count or 0) + 1
        # If the remote now says it's deleted, also reflect it
        if isinstance(data, dict) and data.get("type") == "Tombstone":
            if not reply.deleted_at:
                forget_notifications_of(iri)
            reply.deleted_at = reply.deleted_at or timezone.now()
        reply.save(
            update_fields=[
                "raw_last_update",
                "raw",
                "content_html",
                "updated_remote",
                "edit_count",
                "deleted_at",
                "updated_at",
            ]
        )
        fp = remote_state.compute_fingerprint(data)
        remote_state.mark_success(state, now=now, fingerprint=fp)
        log_evt(
            "reply.refresh.updated",
            reply_id=iri,
            host=state.host,
            kind=state.kind,
            status=status,
            elapsed_ms=elapsed_ms,
            edit_count=reply.edit_count,
            budget_remaining=budget_remaining,
        )
        if getattr(settings, "FEDI_PUSH_UPDATES_ENABLED", False):
            broadcast({"iri": iri, "kind": "reply", "event": "updated"})
        return {"ok": True, "status": status, "updated": True}

    # No change
    remote_state.mark_success(state, now=now)
    log_evt(
        "reply.refresh.result",
        reply_id=iri,
        host=state.host,
        kind=state.kind,
        status=status,
        not_modified=True,
        elapsed_ms=elapsed_ms,
        budget_remaining=budget_remaining,
    )
    return {"ok": True, "status": status, "not_modified": True}


# ------------------------------
# Actor refresh (followers / authors)
# ------------------------------


def refresh_actor(actor_iri: str, *, budget_remaining: float | None = None) -> FetchResult:
    """Refresh remote actor to update profile fields/inboxes on our side.

    Updates matching FediFollower rows (display name, avatar, inboxes), and keeps
    the account's own row when someone here follows it or is followed by it.
    """
    actor_iri = normalize_ap_id(actor_iri)
    if is_suspended(actor_iri):
        FediRemoteState.objects.filter(ap_id=actor_iri, kind=FediRemoteState.ACTOR).delete()
        return {"ok": True, "status": 0, "reason": "suspended"}
    state = remote_state.get_or_create(actor_iri, FediRemoteState.ACTOR)
    etag = state.etag or None
    lastmod = state.last_modified or None

    log_evt(
        "actor.refresh.start",
        remote_actor=actor_iri,
        host=state.host,
        kind=state.kind,
        has_etag=bool(etag),
        has_lastmod=bool(lastmod),
        budget_remaining=budget_remaining,
    )
    t0 = time.monotonic()
    status, data, resp = _http_get_ap(actor_iri, etag=etag, last_modified=lastmod)
    elapsed_ms = int((time.monotonic() - t0) * 1000)
    now = timezone.now()

    if status == 304:
        remote_state.mark_success(state, now=now)
        log_evt(
            "actor.refresh.result",
            remote_actor=actor_iri,
            host=state.host,
            kind=state.kind,
            status=status,
            not_modified=True,
            elapsed_ms=elapsed_ms,
            budget_remaining=budget_remaining,
        )
        return {"ok": True, "status": status, "not_modified": True}

    if status == 429:
        retry = 0
        if resp is not None:
            ra = resp.headers.get("Retry-After")
            if ra:
                try:
                    retry = int(ra)
                except ValueError:
                    retry = 0
        delay = remote_state.mark_error(state, now=now, backoff_seconds=retry or None)
        log_evt(
            "actor.refresh.result",
            remote_actor=actor_iri,
            host=state.host,
            kind=state.kind,
            status=status,
            ok=False,
            retry_after=retry,
            elapsed_ms=elapsed_ms,
            backoff_seconds=delay,
            budget_remaining=budget_remaining,
        )
        return {"ok": False, "status": status, "reason": "rate-limited"}

    if not (200 <= status < 300) or not isinstance(data, dict):
        delay = remote_state.mark_error(state, now=now)
        log_evt(
            "actor.refresh.result",
            remote_actor=actor_iri,
            host=state.host,
            kind=state.kind,
            status=status,
            ok=False,
            elapsed_ms=elapsed_ms,
            backoff_seconds=delay,
            budget_remaining=budget_remaining,
        )
        return {"ok": False, "status": status, "reason": "http-error"}

    if resp is not None:
        remote_state.set_validators(
            state,
            etag=resp.headers.get("ETag"),
            last_modified=resp.headers.get("Last-Modified"),
        )

    # Whether the profile was fetched because it was due or pushed by its own
    # server, what it says about the followers pointing at it is the same.
    updated = refresh_follower_records(actor_iri, data)
    # A follow whose account was never kept here leaves it named only by its
    # address on every list it is in.
    if (
        FediFollower.objects.filter(remote_actor_id=actor_iri).exists()
        or FediFollowing.objects.filter(remote_actor_id=actor_iri).exists()
    ):
        remember_actor(actor_iri, data)
    fp = remote_state.compute_fingerprint(data)
    remote_state.mark_success(state, now=now, fingerprint=fp)
    if updated:
        log_evt(
            "actor.refresh.updated",
            remote_actor=actor_iri,
            host=state.host,
            kind=state.kind,
            status=status,
            followers_updated=updated,
            elapsed_ms=elapsed_ms,
            budget_remaining=budget_remaining,
        )
    else:
        log_evt(
            "actor.refresh.result",
            remote_actor=actor_iri,
            host=state.host,
            kind=state.kind,
            status=status,
            not_modified=True,
            elapsed_ms=elapsed_ms,
            budget_remaining=budget_remaining,
        )
    return {"ok": True, "status": status, "updated": bool(updated), "not_modified": not updated}


# ------------------------------
# A peer's list nobody here follows
# ------------------------------


def refresh_list_note(iri: str, *, budget_remaining: float | None = None) -> FetchResult:
    """Ask whether the post carrying a peer's list still stands, its author followed by nobody here.

    Their server tells its followers when the post is taken down or narrowed,
    and nobody else: a list read off an outbox, or kept after the last follow
    went, would otherwise be shown here as it was for good. Asked as this
    server, and whatever the answer, not again for ``LIST_CHECK_EVERY``. Gone —
    a 404, a 410 or a Tombstone — the list and its post are forgotten; still
    there, the post is kept as it now reads, so a narrowed one narrows the list.

    Only a public list is asked about: one kept for fewer than everyone is
    refused to this server whether it stands or not, and its ``Delete`` reaches
    the members it is for.
    """
    iri = normalize_ap_id(iri)
    row = FediRemoteList.objects.filter(note_id=iri).first()
    if (
        row is None
        or row.audience != PUBLIC_AUDIENCE
        or followed_here([row.remote_actor_id])
        or is_suspended(row.remote_actor_id)
    ):
        # Nothing left to ask about, nothing its answer could tell, or a follower
        # here whom its Delete reaches.
        FediRemoteState.objects.filter(ap_id=iri, kind=FediRemoteState.NOTE).delete()
        return {"ok": True, "status": 0, "reason": "not-refetchable"}
    state = remote_state.get_or_create(iri, FediRemoteState.NOTE)
    # Written before asking, so that an answer that brings its worker down is not
    # asked for again at the next page drawn, nor by the next sweep.
    asked = timezone.now()
    state.last_checked_at, state.next_retry_at = asked, asked + LIST_CHECK_EVERY
    state.save(update_fields=["last_checked_at", "next_retry_at", "updated_at"])
    # Asked as its server minted it: NeoDB's ends in a slash, and the bare one is
    # a redirect.
    minted = (
        FediRemoteActivity.objects.filter(remote_actor_id=row.remote_actor_id, object_id=iri)
        .values_list("payload__object__id", flat=True)
        .first()
    )
    status, data, resp = _http_get_ap(minted if isinstance(minted, str) else iri)
    now = timezone.now()
    if status in (404, 410) or (
        200 <= status < 300 and isinstance(data, dict) and data.get("type") == "Tombstone"
    ):
        forget_carried_list(row)
        remote_state.mark_success(state, now=now)
        log_evt("list.refresh.gone", note_id=iri, host=state.host, status=status)
        return {"ok": True, "status": status, "deleted": True}
    note = as_fetched(data, getattr(resp, "signed_by", None))
    if (
        not 200 <= status < 300
        or not isinstance(note, dict)
        or note.get("type") != "Note"
        or not isinstance(note.get("id"), str)
        or normalize_ap_id(note["id"]) != iri
    ):
        remote_state.mark_error(state, now=now, backoff_seconds=_LIST_CHECK_SECONDS)
        log_evt(
            "list.refresh.result",
            note_id=iri,
            host=state.host,
            status=status,
            ok=False,
            budget_remaining=budget_remaining,
        )
        return {"ok": False, "status": status, "reason": "http-error"}
    record_remote_activity(
        row.remote_actor_id,
        {"id": note["id"], "type": "Update", "actor": row.remote_actor_id, "object": note},
        chase_answers=False,
    )
    remote_state.mark_success(state, now=now)
    log_evt(
        "list.refresh.result",
        note_id=iri,
        host=state.host,
        status=status,
        budget_remaining=budget_remaining,
    )
    return {"ok": True, "status": status}


# ------------------------------
# Batch helpers
# ------------------------------


def _read_again(kind: str, iri: str, *, budget_remaining: float | None = None) -> FetchResult:
    """Read one row again; whatever its answer sets off costs that row and nothing else.

    Past here an error would end the batch: nothing behind the row would be read,
    and the row, not marked, would come first in the next one too. So any failure,
    whatever raised it, is the row's own, and the row is backed off.
    """
    try:
        if kind == FediRemoteState.ACTOR:
            return refresh_actor(iri, budget_remaining=budget_remaining)
        if kind == FediRemoteState.NOTE:
            return refresh_list_note(iri, budget_remaining=budget_remaining)
        return refresh_reply(iri, budget_remaining=budget_remaining)
    except Exception:
        logger.exception("Reading %s %.200r again failed", kind, iri)
        _back_off(kind, iri)
        return {"ok": False, "status": 0, "reason": "failed"}


def _back_off(kind: str, iri: str) -> None:
    """Mark a row that failed, as the database now has it.

    The refresh held its own copy, which may carry changes it never saved, and it
    may have deleted the row. A list check keeps its own pace.
    """
    backoff = _LIST_CHECK_SECONDS if kind == FediRemoteState.NOTE else None
    try:
        for state in FediRemoteState.objects.filter(
            ap_id__in=[iri, normalize_ap_id(iri)], kind=kind
        ):
            remote_state.mark_error(state, now=timezone.now(), backoff_seconds=backoff)
    except Exception:
        logger.exception("Backing off %s %.200r failed", kind, iri)


def refresh_recent_replies(limit: int = 200, days: int = 30) -> dict:
    """Refresh a batch of the most recent replies we know about.

    Chooses replies that are **not** deleted locally and were published
    in the last `days`. Uses stored ETag/Last-Modified for efficiency.
    """
    qs = FediReply.objects.filter(deleted_at__isnull=True).order_by("-published")
    if days:
        since = timezone.now() - timezone.timedelta(days=days)
        qs = qs.filter(published__gte=since)

    count = 0
    updated = 0
    deleted = 0
    errors = 0
    for reply in qs[:limit]:
        res = _read_again(FediRemoteState.REPLY, reply.ap_id)
        count += 1
        if res.get("deleted"):
            deleted += 1
        elif res.get("updated"):
            updated += 1
        elif not res.get("ok", False):
            errors += 1
    return {"scanned": count, "updated": updated, "deleted": deleted, "errors": errors}


def refresh_remote_batch(limit: int = 100, hard_ttl_days: int = 30) -> dict:
    """Refresh remote entities based on ``FediRemoteState`` scheduling."""

    now = timezone.now()
    cutoff = now - timezone.timedelta(days=hard_ttl_days)

    qs_err = FediRemoteState.objects.filter(
        next_retry_at__isnull=False, next_retry_at__lte=now
    ).order_by("next_retry_at")
    qs_new = FediRemoteState.objects.filter(
        last_checked_at__isnull=True, next_retry_at__isnull=True
    ).order_by("created_at")
    qs_stale = FediRemoteState.objects.filter(last_checked_at__lte=cutoff).order_by(
        "last_checked_at"
    )

    states: list[FediRemoteState] = []
    for qs in (qs_err, qs_new, qs_stale):
        needed = limit - len(states)
        if needed <= 0:
            break
        states.extend(list(qs[:needed]))
    return refresh_states(states)


def refresh_states(states: list[FediRemoteState]) -> dict:
    """Read each of these again, as far as its lock and its host's budget allow.

    A row its host's budget turns away is named in ``throttled_ids``, with the
    seconds until the budget has room in ``retry_in``, and its lock is let go:
    the lock says a row was read a moment ago, and this one was not.
    """
    now = timezone.now()
    processed = throttled = updated = deleted = errors = 0
    throttled_ids: list[int] = []
    retry_in = 0
    for state in states:
        if not _acquire_lock(state.ap_id):
            continue
        allowed, wait, tokens = HOST_BUDGET.consume(state.host)
        if not allowed:
            cache.delete(_lock_key(state.ap_id))
            state.next_retry_at = now + timezone.timedelta(seconds=int(wait) + 1)
            state.save(update_fields=["next_retry_at", "updated_at"])
            throttled_ids.append(state.pk)
            retry_in = max(retry_in, int(wait) + 1)
            log_evt(
                "refresh.throttled",
                ap_id=state.ap_id,
                host=state.host,
                kind=state.kind,
                wait_seconds=int(wait),
                budget_remaining=tokens,
            )
            throttled += 1
            continue
        res = _read_again(state.kind, state.ap_id, budget_remaining=tokens)
        processed += 1
        if res.get("deleted"):
            deleted += 1
        elif res.get("updated"):
            updated += 1
        elif not res.get("ok", False):
            errors += 1
    return {
        "processed": processed,
        "throttled": throttled,
        "throttled_ids": throttled_ids,
        "retry_in": retry_in,
        "updated": updated,
        "deleted": deleted,
        "errors": errors,
    }
