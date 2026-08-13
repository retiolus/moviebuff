"""Pull a followed account's own posts so its profile is not blank.

ActivityPub delivers what an account publishes *after* you follow it. Everything
it published before is only reachable by reading its outbox, which is what this
module does once a follow is accepted. Mastodon deliberately skips this step;
for a movie log an empty profile is useless, so MovieBuff reads the outbox, but
bounded and only from a server whose posts it can actually interpret.
"""

from __future__ import annotations

from datetime import timedelta
from urllib.parse import urlparse

from django.utils import timezone

from fedi.models import FediRemoteActivity, FediRemoteActor
from fedi.services.collections import collection_items
from fedi.services.movies import (
    ensure_movie_from_note,
    forget_remote_review,
    upsert_remote_review,
)
from fedi.services.tv import (
    ensure_subject_from_note,
    forget_remote_tv_review,
    level_of,
    show_of,
    upsert_remote_tv_review,
)
from fedi.utils import fetch_actor, is_moviebuff_actor, sanitize_remote_html
from moviebuff.logs import log_evt

# Verbs that carry a Note we can show. Anything else is another server's
# business and is left alone.
STORED_TYPES = ("Create", "Update")

OUTBOX_MAX_ITEMS = 60
SYNC_TTL_HOURS = 6


def actor_defaults(actor_id: str, data: dict) -> dict:
    """Return the profile fields worth keeping for any remote actor."""
    icon = data.get("icon")
    url = data.get("url")
    if isinstance(url, list):
        url = next((u for u in url if isinstance(u, str)), "")
    if isinstance(url, dict):
        url = url.get("href", "")
    fallback_name = urlparse(actor_id).path.rsplit("/", 1)[-1]
    return {
        "username": data.get("preferredUsername") or fallback_name,
        "display_name": data.get("name") or data.get("preferredUsername") or "",
        "avatar_url": icon.get("url", "") if isinstance(icon, dict) else "",
        "summary": sanitize_remote_html(data.get("summary") or ""),
        "profile_url": url if isinstance(url, str) else "",
        "is_moviebuff": is_moviebuff_actor(actor_id, data),
        "host": urlparse(actor_id).hostname or "",
    }


def _note_of(activity) -> tuple[str, dict] | None:
    """Return ``(ap_id, activity)`` when the entry carries a usable Note."""
    if not isinstance(activity, dict):
        # A bare IRI would cost one fetch each. The inbox brings the object
        # along next time the account posts, so it is not worth the traffic.
        return None
    ap_id = activity.get("id")
    obj = activity.get("object")
    if not isinstance(ap_id, str) or not isinstance(obj, dict):
        return None
    if activity.get("type") not in STORED_TYPES or obj.get("type") != "Note":
        return None
    return ap_id, activity


def _store(remote_actor: FediRemoteActor, ap_id: str, payload: dict) -> bool:
    """Upsert one remote activity. Returns whether it was new."""
    # An outbox is not a licence to publish under someone else's name.
    if urlparse(ap_id).hostname != remote_actor.host:
        return False
    activity, created = FediRemoteActivity.objects.update_or_create(
        ap_id=ap_id,
        defaults={
            "remote_actor": remote_actor,
            "type": payload.get("type", "Create"),
            "payload": payload,
        },
    )
    # Filed against the subject here and now, while the payload is at hand: the
    # pages that show it must not resolve a subject, let alone fetch one, inline.
    # A note is a movie mark or a TV mark; each filer leaves the other's alone.
    obj = payload.get("object")
    if isinstance(obj, dict):
        upsert_remote_review(remote_actor, obj)
        upsert_remote_tv_review(remote_actor, obj)
        _file_under_title(activity, obj)
    return created


def _file_under_title(activity, obj: dict) -> None:
    """Point a mark at a title that did not exist when the mark was stored.

    Storing it looked the title up and found nothing, because the two filers
    above are what bring in a title this server has never seen — and they run
    after. So this runs after them, and only for the marks still unfiled.
    """
    if activity.movie_id or activity.show_id:
        return
    movie = ensure_movie_from_note(obj, allow_fetch=False)
    show = None
    if movie is None:
        subject = ensure_subject_from_note(obj)
        show = show_of(subject, level_of(subject)) if subject is not None else None
    if movie is None and show is None:
        return
    FediRemoteActivity.objects.filter(pk=activity.pk).update(movie=movie, show=show)


def sync_remote_actor(actor_id: str, *, max_items: int = OUTBOX_MAX_ITEMS) -> dict:
    """Refresh a remote actor's profile and backfill its recent posts.

    Only a MovieBuff server has its outbox read: another server's posts are not
    viewings, and showing them as such would be a lie.
    """
    result = {"actor": actor_id, "stored": 0, "seen": 0, "read_outbox": False}

    try:
        data = fetch_actor(actor_id)
    except Exception as exc:
        log_evt("remote.sync.actor.failed", remote_actor=actor_id, error=str(exc))
        return result

    defaults = actor_defaults(actor_id, data)
    remote_actor, _ = FediRemoteActor.objects.update_or_create(
        id=actor_id, defaults=defaults
    )
    log_evt(
        "remote.sync.actor.ok",
        remote_actor=actor_id,
        moviebuff=defaults["is_moviebuff"],
    )

    outbox = data.get("outbox")
    if isinstance(outbox, dict):
        outbox = outbox.get("id")
    if not defaults["is_moviebuff"]:
        # There is no outbox to read here, but the profile above was just
        # refreshed, and that is the whole of what this account gets. Saying so
        # is what starts the clock: without it every page view would ask for
        # this work again.
        FediRemoteActor.objects.filter(pk=remote_actor.pk).update(
            last_synced_at=timezone.now()
        )
        return result
    if not isinstance(outbox, str):
        return result

    result["read_outbox"] = True
    items = collection_items(outbox, reference_uri=actor_id, max_items=max_items)
    result["seen"] = len(items)

    for entry in items:
        parsed = _note_of(entry)
        if parsed is not None and _store(remote_actor, *parsed):
            result["stored"] += 1

    FediRemoteActor.objects.filter(pk=remote_actor.pk).update(
        last_synced_at=timezone.now()
    )
    log_evt(
        "remote.sync.outbox.done",
        remote_actor=actor_id,
        seen=result["seen"],
        stored=result["stored"],
    )
    return result


def record_remote_activity(remote_actor_id: str, activity: dict):
    """Store a Note that arrived in the inbox from an account we follow.

    Keyed on the activity id, so the same delivery twice leaves one row
    (ActivityPub §7: delivery has to be idempotent).
    """
    parsed = _note_of(activity)
    if parsed is None:
        return None

    remote_actor = FediRemoteActor.objects.filter(id=remote_actor_id).first()
    if remote_actor is None:
        try:
            data = fetch_actor(remote_actor_id)
        except Exception as exc:
            log_evt(
                "remote.record.actor.failed",
                remote_actor=remote_actor_id,
                error=str(exc),
            )
            return None
        remote_actor = FediRemoteActor.objects.create(
            id=remote_actor_id, **actor_defaults(remote_actor_id, data)
        )

    ap_id, payload = parsed
    if not _store(remote_actor, ap_id, payload):
        return None
    log_evt("remote.record.stored", remote_actor=remote_actor_id, ap_id=ap_id)
    return FediRemoteActivity.objects.filter(ap_id=ap_id).first()


def forget_remote_object(remote_actor_id: str, object_id: str) -> int:
    """Drop the stored activity for a Note its author deleted (ActivityPub §6.4)."""
    if not object_id:
        return 0
    removed, _ = FediRemoteActivity.objects.filter(
        remote_actor_id=remote_actor_id, payload__object__id=object_id
    ).delete()
    forget_remote_review(object_id)
    forget_remote_tv_review(object_id)
    if removed:
        log_evt(
            "remote.record.deleted", remote_actor=remote_actor_id, object_id=object_id
        )
    return removed


def sync_is_due(remote_actor: FediRemoteActor, *, ttl_hours: int = SYNC_TTL_HOURS) -> bool:
    """Return whether this actor is worth asking about again.

    Every cached account ages, not only the ones running MovieBuff: a page that
    no longer fetches a profile as it renders it is a page showing whatever the
    last refresh stored, and this is what decides that there was one.
    """
    if remote_actor.last_synced_at is None:
        return True
    return timezone.now() - remote_actor.last_synced_at > timedelta(hours=ttl_hours)
