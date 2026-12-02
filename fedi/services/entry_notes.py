"""The note a member's entry publishes: one builder for a film's and a series' alike.

Sent once, when first written; a past record goes to nobody (``FediActivity.backfilled``).
"""

from __future__ import annotations

import mimetypes
from uuid import uuid4

from django.contrib.auth.base_user import AbstractBaseUser
from django.db import models
from django.utils import timezone

from fedi.audience import Visibility, addressed_as, widest
from fedi.models import FediActivity
from fedi.services.domains import published_as
from fedi.services.note_collections import note_collections
from fedi.services.notes import (
    forget_note,
    mentioned_by,
    note_at,
    note_visibility,
    start_over_if_moved,
    tell_the_mentioned,
    withdraw_note,
)
from fedi.services.pieces import attach_pieces
from fedi.services.standings import publish_removal
from fedi.utils import (
    AP_CONTEXT,
    ap_actor,
    fan_out_after_commit,
    new_activity_id,
    note_address,
    update_id,
)
from moviebuff.sensitive_titles import categories_of, is_explicit
from moviebuff.viewing_dates import recorded_moment

# What a note keeps when only its body is rewritten.
_NOTE_FRAME = (
    "id",
    "type",
    "attributedTo",
    "url",
    "to",
    "cc",
    "published",
    "likes",
    "shares",
    "replies",
)


def pictured(body: dict, title) -> dict:
    """``body`` with ``title``'s poster attached, marked sensitive for a sensitive title."""
    url = title.poster_url_card
    if url:
        media_type, _ = mimetypes.guess_type(url)
        body["attachment"] = [
            {
                "type": "Document",
                "mediaType": media_type or "image/jpeg",
                "url": url,
                "name": f"Poster: {title.title}",
            }
        ]
    if categories_of(title):
        body["sensitive"] = True
    return body


def _note_id(row: models.Model) -> str:
    """Give ``row`` a stable note identity, if it has none, and return its address."""
    if not row.fedi_review_uuid:
        row.fedi_review_uuid = uuid4()
    note_id = note_address(row.fedi_review_uuid)
    row.ap_object_id = note_id
    type(row)._base_manager.filter(pk=row.pk).update(
        fedi_review_uuid=row.fedi_review_uuid, ap_object_id=note_id
    )
    return note_id


def links_names(row: models.Model, *, delivered: bool) -> bool:
    """Whether ``row``'s words link the accounts they name: written to go out, or already out
    naming them. An entry kept to its author names nobody.
    """
    if row.visibility == Visibility.DIRECT:
        return False
    held = row.activity.payload.get("object") if row.activity is not None else None
    return delivered or bool(mentioned_by(held))


def write_entry_note(
    user: AbstractBaseUser,
    row: models.Model,
    body: dict,
    *,
    pieces: str,
    delivered: bool,
    sent: bool | None = None,
    news: bool = False,
) -> FediActivity | None:
    """Publish ``body`` as the note ``row`` carries, or rewrite it.

    ``sent`` counts only for a first note, a rewrite follows it; ``news`` sends it anyway.
    """
    actor = getattr(user, "fediactor", None)
    if not actor:
        return None
    if row.activity is not None:
        sent = not row.activity.backfilled
    elif sent is None:
        raise ValueError("A first note needs to be told whether it is news.")
    sent = sent or news
    # A note published anew keeps the day its source gave the one it replaces.
    recorded = recorded_moment() or getattr(row.activity, "recorded_at", None)

    start_over_if_moved(user, row)
    visibility = note_visibility(user, row)
    before = mentioned_by(row.activity.payload.get("object")) if row.activity is not None else []
    # An entry kept to its author names nobody: "Only me" never leaves the server.
    named = mentioned_by(body) if visibility != Visibility.DIRECT else []
    addressing = addressed_as(visibility, actor.followers_url, named)
    note_id = _note_id(row)
    now = timezone.now().isoformat()
    note = {
        "id": note_id,
        "type": "Note",
        "attributedTo": actor.actor_id,
        "url": note_id,
        **addressing,
        **body,
        "published": now,
    }
    note.update(note_collections(row.fedi_review_uuid, note, new=row.activity is None))

    is_update = row.activity is not None
    activity_type = "Update" if is_update else "Create"
    activity_id = update_id(note_id) if is_update else new_activity_id()
    payload = {
        "@context": AP_CONTEXT,
        "id": activity_id,
        "type": activity_type,
        "actor": ap_actor(actor),
        **addressing,
        "object": note,
        "published": now,
    }
    if is_update:
        note["published"] = row.activity.payload.get("object", {}).get("published", now)
        note["updated"] = now
        payload["published"] = row.activity.payload.get("published", now)
        payload["updated"] = now

    # Must run after the times are settled and before the payload is stored: a catalogue keeps
    # the newest of two entries by comparing them.
    attach_pieces(note, pieces)

    if is_update:
        act = row.activity
        act.type = activity_type
        act.payload = payload
        fields = ["type", "payload", "updated_at"]
        if sent and act.backfilled:
            act.backfilled = False
            fields.append("backfilled")
        if recorded is not None and act.recorded_at is None:
            act.recorded_at = recorded
            fields.append("recorded_at")
        # Only a note still standing, for the same readers, is edited in place:
        # :func:`fedi.services.notes.start_over_if_moved` sent every other to a new one.
        act.save(update_fields=fields)
    else:
        act = FediActivity.objects.create(
            actor=actor,
            ap_id=activity_id,
            type=activity_type,
            payload=payload,
            visibility=visibility,
            narrowed_by_limit=visibility != row.visibility,
            backfilled=not sent,
            recorded_at=recorded,
        )
        row.activity = act
        type(row)._base_manager.filter(pk=row.pk).update(activity=act)

    if delivered:
        fan_out_after_commit(act)
        if not act.backfilled and act.visibility != Visibility.DIRECT:
            tell_the_mentioned(act, before=before)
    return act


def write_fresh_note(
    user: AbstractBaseUser,
    body: dict,
    *,
    visibility: str,
    pieces: str,
    delivered: bool,
    sent: bool,
    title=None,
) -> FediActivity | None:
    """Publish ``body`` as a note of its own, at an address no row keeps.

    For a statement made once and never edited, such as a watchlist line about ``title``.
    """
    actor = getattr(user, "fediactor", None)
    if not actor:
        return None
    now = timezone.now().isoformat()
    note_uuid = uuid4()
    activity_id = new_activity_id()
    note_id = note_address(note_uuid)
    visibility = published_as(actor, visibility, adult=is_explicit(title))
    addressing = addressed_as(visibility, actor.followers_url)
    note = {
        "id": note_id,
        "type": "Note",
        "attributedTo": actor.actor_id,
        "url": note_id,
        **addressing,
        **body,
        "published": now,
    }
    attach_pieces(note, pieces)
    note.update(note_collections(note_uuid, note, new=True))
    payload = {
        "@context": AP_CONTEXT,
        "id": activity_id,
        "type": "Create",
        "actor": ap_actor(actor),
        **addressing,
        "object": note,
        "published": now,
    }
    act = FediActivity.objects.create(
        actor=actor,
        ap_id=activity_id,
        type="Create",
        payload=payload,
        visibility=visibility,
        backfilled=not sent,
        recorded_at=recorded_moment(),
    )
    if delivered:
        fan_out_after_commit(act)
    return act


def rewrite_unsent(user: AbstractBaseUser, note_id: str, body: dict, *, pieces: str) -> None:
    """Rewrite in place, delivered to nobody, the note at ``note_id`` that no row keeps."""
    act = note_at(user, note_id)
    if act is None or act.deleted_at is not None:
        return
    held = act.payload.get("object", {})
    now = timezone.now().isoformat()
    note = {key: held[key] for key in _NOTE_FRAME if key in held}
    note.update(body)
    note["updated"] = now
    attach_pieces(note, pieces)
    act.type = "Update"
    kept = {
        key: act.payload[key] for key in ("@context", "actor", "to", "cc") if key in act.payload
    }
    act.payload = {
        **kept,
        "id": update_id(note["id"]),
        "type": "Update",
        "object": note,
        "published": act.payload.get("published", now),
        "updated": now,
    }
    act.save(update_fields=["type", "payload", "updated_at"])


def take_down(user: AbstractBaseUser, row: models.Model) -> None:
    """Withdraw the note ``row`` published, from everybody who could read it."""
    withdraw_note(user, getattr(row, "activity", None), row.ap_object_id)


def take_down_for_good(user: AbstractBaseUser, row: models.Model) -> None:
    """Withdraw ``row``'s note and let the row forget it, so its next one is new."""
    act = getattr(row, "activity", None) or note_at(user, row.ap_object_id)
    if act is not None and act.deleted_at is None:
        withdraw_note(user, act, row.ap_object_id)
    if hasattr(row, "activity"):
        forget_note(row)
    else:
        row.ap_object_id = ""
        type(row)._base_manager.filter(pk=row.pk).update(ap_object_id="")


def widest_standing(notes) -> FediActivity | None:
    """Of some notes, the one still standing that reaches the most readers."""
    standing = [note for note in notes if note is not None and note.deleted_at is None]
    reach = widest(note.visibility for note in standing)
    return next((note for note in standing if note.visibility == reach), None)


def announce_off_shelf(
    user: AbstractBaseUser, act: FediActivity | None, *, item_url: str, wire_state: str
) -> None:
    """Tell the readers of ``act`` that its subject has left the shelf it put it on.

    Said only for a note still standing, and addressed as the note was.
    """
    if act is None or act.deleted_at is not None:
        return
    publish_removal(user, item_url=item_url, wire_state=wire_state, visibility=act.visibility)
