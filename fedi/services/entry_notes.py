"""The note a member's entry publishes: one builder for a film's and a series' alike.

What a viewing, a watchlist line or a standing says is each domain's own business
(:mod:`movies.publishing`, :mod:`tv.services.publishing`); the note that carries it —
its address, its audience, ``Create`` or ``Update``, the times it wears and whether
it is delivered — is the same thing for all of them, and written here.

Whether a note is *sent* is decided once, when it is first written, by whoever
wrote the entry: news goes to the followers, a record of the past is published
and delivered to nobody (``FediActivity.backfilled``). Every later rewrite follows
that first answer, except words written as a review, which are news whenever they
are written.
"""

from __future__ import annotations

import mimetypes
from uuid import uuid4

from django.conf import settings
from django.contrib.auth.base_user import AbstractBaseUser
from django.db import models, transaction
from django.urls import reverse
from django.utils import timezone

from fedi.audience import addressed_as, widest
from fedi.models import FediActivity
from fedi.services.domains import published_as
from fedi.services.notes import (
    forget_note,
    note_at,
    note_collections,
    note_visibility,
    start_over_if_moved,
    withdraw_note,
)
from fedi.services.pieces import attach_pieces
from fedi.services.standings import publish_removal
from fedi.utils import AP_CONTEXT, absolute_url, ap_actor, enqueue_fanout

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


def poster_attachment(url: str, name: str = "") -> list[dict]:
    """Return the one-element attachment list a poster travels as."""
    media_type, _ = mimetypes.guess_type(url)
    attachment = {"type": "Document", "mediaType": media_type or "image/jpeg", "url": url}
    if name:
        attachment["name"] = name
    return [attachment]


def may_deliver(user: AbstractBaseUser) -> bool:
    """Whether what ``user`` publishes may leave this server."""
    profile = getattr(user, "userprofile", None)
    return bool(settings.ACTIVITYPUB_ENABLED and profile and profile.fedi_enabled)


def _note_id(row: models.Model) -> str:
    """Give ``row`` a stable note identity, if it has none, and return its address."""
    if not row.fedi_review_uuid:
        row.fedi_review_uuid = uuid4()
    note_id = absolute_url(reverse("note_object", args=[row.fedi_review_uuid]))
    row.ap_object_id = note_id
    type(row)._base_manager.filter(pk=row.pk).update(
        fedi_review_uuid=row.fedi_review_uuid, ap_object_id=note_id
    )
    return note_id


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

    start_over_if_moved(user, row)
    visibility = note_visibility(user, row)
    addressing = addressed_as(visibility, actor.followers_url)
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
    note.update(note_collections(row.fedi_review_uuid))

    is_update = row.activity is not None
    activity_type = "Update" if is_update else "Create"
    activity_id = absolute_url(reverse("activity", args=[uuid4()]))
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

    # After the times are settled and before the payload is stored: a piece wears
    # the note's own published and updated, and a catalogue keeps the newest of two
    # entries by comparing them.
    attach_pieces(note, pieces)

    if is_update:
        act = row.activity
        act.ap_id = activity_id
        act.type = activity_type
        act.payload = payload
        fields = ["ap_id", "type", "payload", "updated_at"]
        if sent and act.backfilled:
            act.backfilled = False
            fields.append("backfilled")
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
        )
        row.activity = act
        type(row)._base_manager.filter(pk=row.pk).update(activity=act)

    if delivered:
        transaction.on_commit(lambda: enqueue_fanout(act))
    return act


def write_fresh_note(
    user: AbstractBaseUser,
    body: dict,
    *,
    visibility: str,
    pieces: str,
    delivered: bool,
    sent: bool,
) -> FediActivity | None:
    """Publish ``body`` as a note of its own, at an address no row keeps.

    For a statement made once and never edited — a film put on the watchlist — whose
    row remembers only where the note can be read.
    """
    actor = getattr(user, "fediactor", None)
    if not actor:
        return None
    now = timezone.now().isoformat()
    note_uuid = uuid4()
    activity_id = absolute_url(reverse("activity", args=[uuid4()]))
    note_id = absolute_url(reverse("note_object", args=[note_uuid]))
    visibility = published_as(actor, visibility)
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
    note.update(note_collections(note_uuid))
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
    )
    if delivered:
        transaction.on_commit(lambda: enqueue_fanout(act))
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
    act.ap_id = absolute_url(reverse("activity", args=[uuid4()]))
    act.type = "Update"
    kept = {
        key: act.payload[key] for key in ("@context", "actor", "to", "cc") if key in act.payload
    }
    act.payload = {
        **kept,
        "id": act.ap_id,
        "type": "Update",
        "object": note,
        "published": act.payload.get("published", now),
        "updated": now,
    }
    act.save(update_fields=["ap_id", "type", "payload", "updated_at"])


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

    Said only for a note still standing — a member who never published anything
    about an entry has nothing to take back — and addressed as the note was, not
    as the entry is now: the readers to tell are the ones who were told.
    """
    if act is None or act.deleted_at is not None:
        return
    publish_removal(user, item_url=item_url, wire_state=wire_state, visibility=act.visibility)
