"""What another server says back to a note this one holds.

Addressed to us (:func:`ingest_reply`), or a followed account's (:func:`keep_answer_in_thread`).
"""

from __future__ import annotations

from urllib.parse import urlparse
from uuid import uuid4

from django.db import transaction
from django.urls import reverse
from django.utils import timezone
from django.utils.html import escape

from moviebuff.logs import log_evt

from ..audience import (
    AS_PUBLIC,
    OPEN_VISIBILITIES,
    Visibility,
    addressed,
    addressed_as,
    standing_for,
    up_to,
)
from ..models import (
    FediActivity,
    FediActor,
    FediFollower,
    FediRemoteActivity,
    FediRemoteActor,
    FediReply,
)
from ..utils import (
    AP_CONTEXT,
    absolute_url,
    address_in,
    ap_actor,
    fan_out_after_commit,
    normalize_ap_id,
    peer_moment,
    same_actor,
    sanitize_remote_html,
    written_by,
)
from ..utils_remote import account_name, display_name_in, is_local_iri, peer_link
from .blocks import kept_apart
from .domains import is_suspended, published_as
from .farewell import remember_reactor
from .languages import labelled, language_of
from .note_collections import note_collections
from .notes import tombstone


def local_note_activity(note_id: str | None) -> FediActivity | None:
    """Return the latest non-deleted activity carrying a given Note.

    Only the two types that carry one: a ``Delete`` names its target as a Tombstone too.
    """
    if not note_id:
        return None
    return (
        FediActivity.objects.filter(
            deleted_at__isnull=True,
            type__in=("Create", "Update"),
            payload__object__id=normalize_ap_id(note_id),
        )
        .order_by("-created_at")
        .first()
    )


def actor_brief(actor: dict) -> dict:
    """Return the little of an actor a reply has to carry to be readable.

    Stored beside the reply: a thread renders without walking back to every server.
    """
    icon = actor.get("icon")
    return {
        "author_actor_id": actor.get("id", ""),
        "author_display_name": display_name_in(actor),
        "author_username": account_name(actor),
        "author_avatar_url": peer_link(icon.get("url")) if isinstance(icon, dict) else "",
        "author_profile_url": peer_link(actor.get("url")) or peer_link(actor.get("id")),
    }


def _handle_of(actor_id: str) -> str:
    """Return ``@name@host`` for an account, the way a Mention spells one."""
    if not actor_id:
        return ""
    host = urlparse(actor_id).hostname or ""
    known = FediRemoteActor.objects.filter(id=actor_id).only("username").first()
    name = known.username if known and known.username else ""
    if not name:
        name = (
            FediReply.objects.filter(author_actor_id=actor_id)
            .exclude(author_username="")
            .values_list("author_username", flat=True)
            .first()
            or ""
        )
    if not name:
        # The last segment of the address, which is what every server minting an actor id out
        # of a username puts there.
        name = urlparse(actor_id).path.rstrip("/").rsplit("/", 1)[-1].lstrip("@")
    return f"@{name}@{host}" if name and host else ""


def mentions_for(actor_ids) -> list:
    """Return the ``Mention`` tags that make an answer a notification.

    Mastodon builds the notification and the "in reply to" line from these.
    """
    tags = []
    for actor_id in dict.fromkeys(actor_ids):
        handle = _handle_of(actor_id)
        if handle:
            tags.append({"type": "Mention", "href": actor_id, "name": handle})
    return tags


def addressed_by(note: dict) -> list:
    """Return the accounts a note names, Public and duplicates aside."""
    named = []
    for field in ("to", "cc"):
        value = note.get(field) if isinstance(note, dict) else None
        if isinstance(value, str):
            value = [value]
        for entry in value or []:
            if isinstance(entry, str) and entry and entry != AS_PUBLIC:
                named.append(entry)
    return list(dict.fromkeys(named))


def _published_at(value):
    """Return when the sender says this was written, or now when no database could keep that."""
    return peer_moment(value) or timezone.now()


def _thread_of(in_reply_to: str):
    """Return the note this answers and where in its thread the answer sits.

    Two shapes count: an answer to one of our notes, and an answer to an answer we hold.
    """
    parent = local_note_activity(in_reply_to)
    if parent is not None:
        return parent, in_reply_to, None, 1
    above = FediReply.objects.filter(ap_id=in_reply_to).first()
    if above is not None:
        return above.parent, above.parent_note_id, above, (above.depth or 1) + 1
    return None, "", None, 0


def answers_here(obj: dict) -> bool:
    """Whether a note answers a note of ours, or an answer this server keeps under one."""
    in_reply_to = address_in(obj.get("inReplyTo")) if isinstance(obj, dict) else ""
    return bool(in_reply_to) and bool(_thread_of(in_reply_to)[1])


def _kept_out_of(parent, parent_reply, author_id: str) -> bool:
    """Whether a block stands between ``author_id`` and whoever they would answer here.

    The post's author, and the answered answer's when it is ours.
    """
    answered = [parent.actor] if parent is not None else []
    if parent_reply is not None and is_local_iri(parent_reply.author_actor_id):
        answered += FediActor.objects.filter(actor_id=parent_reply.author_actor_id)
    return any(kept_apart(actor, author_id) for actor in answered)


def _not_theirs(ap_id: str, author_id: str, obj: dict) -> bool:
    """Whether an answer is not its sender's to store, or to edit, under that address.

    One addressed to us needs no follow, so a stranger's server writes the address.
    """
    held = FediReply.objects.filter(ap_id=ap_id).values_list("author_actor_id", flat=True).first()
    if written_by(author_id, obj) and (held is None or same_actor(held, author_id)):
        return False
    log_evt("reply.refused.not_theirs", object_id=ap_id, remote_actor=author_id)
    return True


def ingest_reply(obj: dict, *, author: dict, tell: bool = False) -> FediReply | None:
    """Store a reply to one of our notes. Returns ``None`` when it is not one.

    ``author`` is the actor document the signature was checked against, not the payload's claim.
    """
    ap_id = address_in(obj.get("id"))
    in_reply_to = address_in(obj.get("inReplyTo"))
    if not ap_id or not in_reply_to or is_suspended(author.get("id") or ""):
        return None
    if _not_theirs(ap_id, author.get("id") or "", obj):
        return None

    parent, parent_note_id, parent_reply, depth = _thread_of(in_reply_to)
    if not parent_note_id:
        return None
    if _kept_out_of(parent, parent_reply, author.get("id") or ""):
        log_evt("reply.refused.blocked", object_id=ap_id, parent_note_id=parent_note_id)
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
            "language": language_of(obj),
            "in_reply_to": in_reply_to,
            "conversation": obj.get("conversation") or "",
            "published": _published_at(obj.get("published")),
            "raw": obj,
            **actor_brief(author),
        },
    )
    if parent is not None:
        remember_reactor(parent.actor, author)
    if not created:
        # An edit, or the same delivery twice. Either way the text above is already the current
        # one; what is recorded here is that it moved.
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
    if created or tell:
        # An edit is the same answer moved, and nobody is told twice that they were answered
        # because the words changed.
        from notifications import services as notify

        notify.replied(reply, notify.remote_brief(author))
    return reply


def _post_here(note_id: str) -> bool:
    """Whether a peer's post at that address is one this server has a copy of."""
    return FediRemoteActivity.objects.filter(
        object_id=note_id, type__in=("Create", "Update")
    ).exists()


def _peer_brief(remote_actor) -> dict:
    """The little of a followed account its answer has to carry to be readable.

    Off our row for them, not the payload: the row is what a signature was checked against.
    """
    return {
        "author_actor_id": remote_actor.id,
        "author_display_name": remote_actor.display_name or remote_actor.username,
        "author_username": remote_actor.username,
        "author_avatar_url": peer_link(remote_actor.avatar_url),
        "author_profile_url": peer_link(remote_actor.profile_url) or peer_link(remote_actor.id),
    }


def keep_answer_in_thread(remote_actor, obj: dict) -> FediReply | None:
    """File a followed account's answer under the post it answers, when we hold it.

    Followed accounts only: keyed on ``inReplyTo`` alone, any server could hang rows anywhere.
    """
    ap_id = address_in(obj.get("id"))
    in_reply_to = address_in(obj.get("inReplyTo"))
    if not ap_id or not in_reply_to or is_suspended(remote_actor.id):
        return None
    if _not_theirs(ap_id, remote_actor.id, obj):
        return None

    above = FediReply.objects.filter(ap_id=in_reply_to).first()
    if above is not None:
        parent, parent_note_id, depth = above.parent, above.parent_note_id, (above.depth or 1) + 1
    else:
        parent = local_note_activity(in_reply_to)
        if parent is None and not _post_here(in_reply_to):
            # A conversation we hold no part of: the answer keeps its own card (see
            # :mod:`fedi.answers`).
            return None
        parent_note_id, depth = in_reply_to, 1
    if _kept_out_of(parent, above, remote_actor.id):
        log_evt("reply.refused.blocked", object_id=ap_id, parent_note_id=parent_note_id)
        return None

    reply, created = FediReply.objects.update_or_create(
        ap_id=ap_id,
        defaults={
            "parent": parent,
            "parent_note_id": parent_note_id,
            "parent_reply": above,
            "parent_reply_ap_id": above.ap_id if above else "",
            "depth": depth,
            "content_html": sanitize_remote_html(obj.get("content") or ""),
            "language": language_of(obj),
            "in_reply_to": in_reply_to,
            "conversation": obj.get("conversation") or "",
            "published": _published_at(obj.get("published")),
            "raw": obj,
            **_peer_brief(remote_actor),
        },
    )
    # Said once. An outbox is walked again and again, and every walk stores the same answers;
    # only the first of them is news.
    if created:
        log_evt(
            "reply.filed",
            object_id=ap_id,
            remote_actor=remote_actor.id,
            parent_note_id=parent_note_id,
            depth=depth,
        )
    return reply


# What one answer may hold. Long enough for anything anybody means to say under a film, short
# enough that a thread stays a thread.
MAX_REPLY_CHARS = 2000


def _as_html(text: str) -> str:
    """Turn what somebody typed into the markup a peer will render.

    Escaped first and marked up after, so tags typed are read as words.
    """
    lines = escape(text.strip()).split("\n")
    return "".join(f"<p>{line}</p>" for line in lines if line.strip())


class AnswerTooWide(Exception):
    """An answer asked to reach more people than the post it answers."""


@transaction.atomic
def post_reply(
    actor,
    parent_note_id: str,
    text: str,
    *,
    parent_reply=None,
    visibility: str = "",
    language: str = "",
) -> FediReply | None:
    """Answer a post, from one of this server's own accounts.

    ``visibility`` never exceeds the answered post's (:class:`AnswerTooWide`).
    """
    text = (text or "").strip()[:MAX_REPLY_CHARS]
    parent_note_id = normalize_ap_id(parent_note_id or "")
    if not text or not parent_note_id:
        return None

    from .reactions import author_of, known_post, minted_id, reply_cap

    post = known_post(parent_note_id, reader=actor)
    if post is None:
        return None
    cap = reply_cap(parent_reply.ap_id if parent_reply is not None else parent_note_id)
    visibility = visibility or cap
    if visibility not in up_to(cap):
        raise AnswerTooWide(parent_note_id)
    visibility = published_as(actor, visibility)
    thread_author = author_of(post)
    # The thing actually answered, not the thread's owner once an answer answers an answer: the
    # owner alone would leave the person replied to unreached.
    answered = parent_reply.author_actor_id if parent_reply else thread_author

    now = timezone.now().isoformat()
    note_uuid = uuid4()
    note_id = absolute_url(reverse("note_object", args=[note_uuid]))
    # As the peer spelled it: their server looks the post up by that string; our row is keyed
    # normalized.
    in_reply_to = (
        minted_id(parent_reply.raw or {}, parent_reply.ap_id)
        if parent_reply
        else minted_id(post, parent_note_id)
    )
    if answered == actor.actor_id:
        # Going on from one's own words: the answer is for whoever they were for.
        ours = addressed_by(parent_reply.raw or {}) if parent_reply else []
        audience = [name for name in ours if name not in (actor.actor_id, actor.followers_url)]
    else:
        audience = [answered] if answered else []
    # The thread's owner still hears of it, unless the answer is kept to a few they are not
    # among.
    onlookers = (
        [thread_author]
        if thread_author
        and thread_author != answered
        and (
            visibility in OPEN_VISIBILITIES
            or parent_reply is None
            or thread_author in addressed({"object": parent_reply.raw or {}})
        )
        else []
    )
    # Everyone the answer names, in the order they are owed it: the person it answers first,
    # since that is who the mentions read for.
    named = list(dict.fromkeys([*audience, *onlookers]))
    addressing = addressed_as(visibility, actor.followers_url, named)
    to, cc = addressing["to"], addressing["cc"]
    if not to and not cc:
        # Kept to its author: written to nobody at all, a note reads as public.
        to = [actor.actor_id]
    note = {
        "id": note_id,
        "type": "Note",
        "attributedTo": actor.actor_id,
        "url": note_id,
        "inReplyTo": in_reply_to,
        "to": to,
        "cc": cc,
        "tag": mentions_for(named),
        "content": _as_html(text),
        **labelled(_as_html(text), language),
        "published": now,
        # An answer is a note like any other: it can be liked, boosted, and answered in its
        # turn, and it has to say where each of those lives.
        **note_collections(note_uuid, {"to": to, "cc": cc}, new=True),
    }
    activity_id = absolute_url(reverse("activity", args=[uuid4()]))
    payload = {
        "@context": AP_CONTEXT,
        "id": activity_id,
        "type": "Create",
        "actor": ap_actor(actor),
        "to": to,
        "cc": cc,
        "object": note,
        "published": now,
    }
    parent = local_note_activity(parent_note_id)
    # Recorded even though nothing here reads it back: it is what the outbox serves, and what a
    # peer walking our history sees the answer in.
    published = FediActivity.objects.create(
        actor=actor,
        ap_id=activity_id,
        type="Create",
        payload=payload,
        visibility=visibility,
    )

    user = actor.user
    profile = getattr(user, "userprofile", None)
    reply = FediReply.objects.create(
        parent=parent,
        parent_note_id=parent_note_id,
        parent_reply=parent_reply,
        parent_reply_ap_id=parent_reply.ap_id if parent_reply else "",
        depth=(parent_reply.depth or 1) + 1 if parent_reply else 1,
        ap_id=note_id,
        author_actor_id=actor.actor_id,
        author_display_name=getattr(profile, "name", "") or user.username,
        author_username=user.username,
        author_avatar_url=getattr(profile, "avatar_url", "") or "",
        author_profile_url=reverse("actor", args=[user.username]),
        content_html=note["content"],
        language=language,
        in_reply_to=in_reply_to,
        published=timezone.now(),
        raw=note,
    )
    log_evt(
        "reply.sent",
        object_id=note_id,
        parent_note_id=parent_note_id,
        depth=reply.depth,
    )
    # Told here, not at the inbox: an answer between two accounts of this server never leaves
    # the process.
    from notifications import services as notify

    notify.replied(reply, notify.local_brief(actor.user))

    # Our followers hear of it as of a film, unless the answer is for the named accounts alone.
    fan_out_after_commit(published)
    _tell_the_named(actor, named, payload, followers_reached=visibility != Visibility.DIRECT)
    return reply


def _tell_the_named(actor, named, payload, *, followers_reached: bool) -> None:
    """Deliver ``payload``, once committed, to each account it names that the fanout did not reach.

    An account of ours needs none: the post is already in the table its pages draw from.
    """
    from ..tasks import _queue, send_to_actor

    delivered = (
        set(
            actor.followers.filter(state=FediFollower.ACCEPTED).values_list(
                "remote_actor_id", flat=True
            )
        )
        if followers_reached
        else set()
    )
    targets = [
        target
        for target in dict.fromkeys(named)
        if target and target not in delivered and not is_local_iri(target)
    ]

    def tell():
        for target in targets:
            _queue(send_to_actor, actor.id, target, payload)

    transaction.on_commit(tell)


@transaction.atomic
def withdraw_reply(actor, reply) -> bool:
    """Take back an answer one of our own accounts wrote (ActivityPub §6.4).

    Tombstoned, not deleted: the thread keeps its shape and a returning Delete finds something.
    """
    if reply is None or reply.author_actor_id != actor.actor_id:
        return False
    # The Create that published it is what a peer walking our outbox reads. Left standing it
    # would go on serving the words we are taking back.
    published = local_note_activity(reply.ap_id)
    if reply.deleted_at is not None and published is None:
        # Two taps on a slow phone: saying gone again is no error. An answer only marked gone,
        # its Create still served, is not gone.
        return True

    now = timezone.now()
    reply.deleted_at = now
    reply.save(update_fields=["deleted_at", "updated_at"])

    visibility = standing_for(published.visibility if published is not None else "")
    if published is not None:
        published.deleted_at = now
        published.save(update_fields=["deleted_at", "updated_at"])

    # Told to whoever we told, read off the answer: the person answered and the thread's owner
    # may differ. Our followers are a collection, not an inbox; the fanout below reaches them.
    told = [name for name in addressed_by(reply.raw) if name != actor.followers_url]
    payload = {
        "@context": AP_CONTEXT,
        "id": absolute_url(reverse("activity", args=[uuid4()])),
        "type": "Delete",
        "actor": ap_actor(actor),
        "object": tombstone(reply.ap_id),
        # Said to whoever the answer was for, or the servers shown the words are not the
        # servers told they are gone — and no others.
        **addressed_as(visibility, actor.followers_url, told),
    }
    withdrawal = FediActivity.objects.create(
        actor=actor,
        ap_id=payload["id"],
        type="Delete",
        payload=payload,
        visibility=visibility,
    )
    log_evt(
        "reply.withdrawn",
        object_id=reply.ap_id,
        parent_note_id=reply.parent_note_id,
    )
    forget_notifications_of(reply.ap_id)
    fan_out_after_commit(withdrawal)
    _tell_the_named(actor, told, payload, followers_reached=visibility != Visibility.DIRECT)
    return True


def forget_reply(target_id: str, *, author_actor_id: str) -> bool:
    """Take down a reply when its own author says so (ActivityPub §6.4).

    Tombstoned, not deleted: the same Delete arrives twice and the tombstone answers the second.
    """
    if not target_id or not author_actor_id:
        return False
    reply = FediReply.objects.filter(
        ap_id=normalize_ap_id(target_id), deleted_at__isnull=True
    ).first()
    # Only the author takes their own words back. Anyone else asking is asking to delete
    # somebody else's.
    if reply is None or not same_actor(reply.author_actor_id, author_actor_id):
        return False
    reply.deleted_at = timezone.now()
    reply.save(update_fields=["deleted_at", "updated_at"])
    log_evt("reply.deleted", object_id=reply.ap_id, remote_actor=author_actor_id)
    forget_notifications_of(reply.ap_id)
    return True


def forget_notifications_of(ap_id: str) -> None:
    """Drop what a deleted answer put on somebody's page: the line saying it was written and any
    about it (it can be liked).
    """
    from notifications import services as notify

    notify.forget_event(ap_id)
    notify.forget_post(ap_id)
