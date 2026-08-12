"""What another server says back to a note of ours.

A reply is not a post. It belongs under the note it answers, not in anybody's
timeline, and it comes from accounts nobody here follows: answering someone is
not asking to be followed by them. So it is stored on its own terms, keyed on
the note it hangs from, and the only thing asked of the sender is the signature
every inbox delivery has to carry anyway.
"""

from __future__ import annotations

from datetime import timezone as datetime_timezone

from django.utils import timezone
from django.utils.dateparse import parse_datetime

from moviebuff.logs import log_evt

from ..models import FediActivity, FediReply
from ..utils import normalize_ap_id, sanitize_remote_html


def local_note_activity(note_id: str | None) -> FediActivity | None:
    """Return the latest non-deleted activity carrying a given Note."""
    if not note_id:
        return None
    return (
        FediActivity.objects.filter(
            deleted_at__isnull=True, payload__object__id=normalize_ap_id(note_id)
        )
        .order_by("-created_at")
        .first()
    )


def actor_brief(actor: dict) -> dict:
    """Return the little of an actor a reply has to carry to be readable.

    The author is stored beside the reply rather than looked up when it is
    read: a thread has to render without walking back to every server that
    took part in it.
    """
    icon = actor.get("icon")
    username = actor.get("preferredUsername", "")
    return {
        "author_actor_id": actor.get("id", ""),
        "author_display_name": actor.get("name", "") or username,
        "author_username": username,
        "author_avatar_url": icon.get("url", "") if isinstance(icon, dict) else "",
        "author_profile_url": actor.get("url") or actor.get("id", ""),
    }


def _published_at(value):
    """Return when the sender says this was written, in a timezone we can store."""
    published = parse_datetime(value or "")
    if published is None:
        return timezone.now()
    if published.tzinfo is None:
        return published.replace(tzinfo=datetime_timezone.utc)
    return published


def _thread_of(in_reply_to: str):
    """Return the note this answers and where in its thread the answer sits.

    Two shapes count: an answer to one of our notes, and an answer to an answer
    we already hold. Anything else is a conversation we are not part of.
    """
    parent = local_note_activity(in_reply_to)
    if parent is not None:
        return parent, in_reply_to, None, 1
    above = FediReply.objects.filter(ap_id=in_reply_to).first()
    if above is not None:
        return above.parent, above.parent_note_id, above, (above.depth or 1) + 1
    return None, "", None, 0


def ingest_reply(obj: dict, *, author: dict) -> FediReply | None:
    """Store a reply to one of our notes. Returns ``None`` when it is not one.

    ``author`` is the actor document the signature was checked against, so the
    name and avatar shown under the reply are the ones its own server serves,
    not something the payload claimed.
    """
    ap_id = normalize_ap_id(obj.get("id") or "")
    in_reply_to = normalize_ap_id(obj.get("inReplyTo") or "")
    if not ap_id or not in_reply_to:
        return None

    parent, parent_note_id, parent_reply, depth = _thread_of(in_reply_to)
    if not parent_note_id:
        return None

    reply, created = FediReply.objects.update_or_create(
        ap_id=ap_id,
        defaults={
            "parent": parent,
            "parent_note_id": parent_note_id,
            "parent_reply": parent_reply,
            "parent_reply_ap_id": parent_reply.ap_id if parent_reply else "",
            "depth": depth,
            "content_html": sanitize_remote_html(obj.get("content") or ""),
            "in_reply_to": in_reply_to,
            "conversation": obj.get("conversation") or "",
            "published": _published_at(obj.get("published")),
            "raw": obj,
            **actor_brief(author),
        },
    )
    if not created:
        # An edit, or the same delivery twice. Either way the text above is
        # already the current one; what is recorded here is that it moved.
        reply.updated_remote = _published_at(obj.get("updated"))
        reply.edit_count += 1
        reply.raw_last_update = obj
        reply.deleted_at = None
        reply.save(
            update_fields=[
                "updated_remote",
                "edit_count",
                "raw_last_update",
                "deleted_at",
                "updated_at",
            ]
        )
    log_evt(
        "reply.received",
        object_id=reply.ap_id,
        remote_actor=reply.author_actor_id,
        parent_note_id=parent_note_id,
        depth=depth,
        new=created,
    )
    return reply


def forget_reply(target_id: str, *, author_actor_id: str) -> bool:
    """Take down a reply when its own author says so (ActivityPub §6.4).

    Kept as a row rather than deleted outright: the same Delete arrives twice
    often enough, and a tombstone answers the second one without going looking
    for something that is no longer there.
    """
    if not target_id or not author_actor_id:
        return False
    reply = FediReply.objects.filter(
        ap_id=normalize_ap_id(target_id), deleted_at__isnull=True
    ).first()
    # Only the author takes their own words back. Anyone else asking is asking
    # to delete somebody else's.
    if reply is None or reply.author_actor_id != author_actor_id:
        return False
    reply.deleted_at = timezone.now()
    reply.save(update_fields=["deleted_at", "updated_at"])
    log_evt("reply.deleted", object_id=reply.ap_id, remote_actor=author_actor_id)
    return True
