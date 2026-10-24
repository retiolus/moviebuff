"""What another server says back to a note this one holds.

A reply belongs under the note it answers, and it comes from accounts nobody
here follows: answering someone is not asking to be followed by them. So it is
stored on its own terms, keyed on the note it hangs from, and the only thing
asked of the sender is the signature every inbox delivery has to carry anyway.

Two ways in, because there are two ways an answer reaches this server. One is
addressed to us — somebody answering a note of ours, whoever they are, checked
at the door by :func:`ingest_reply`. The other is an account somebody here
follows answering a post of somebody else's that this server happens to hold a
copy of: nothing about it is addressed here, it arrives as one more post in
their outbox, and :func:`keep_answer_in_thread` is what puts it under the post
as well as in the feed. What makes the second one safe is that it is only ever
reached for an account somebody follows.
"""

from __future__ import annotations

from datetime import UTC
from urllib.parse import urlparse
from uuid import uuid4

from django.urls import reverse
from django.utils import timezone
from django.utils.dateparse import parse_datetime
from django.utils.html import escape

from moviebuff.logs import log_evt

from ..models import (
    FediActivity,
    FediFollower,
    FediRemoteActivity,
    FediRemoteActor,
    FediReply,
)
from ..utils import (
    AP_CONTEXT,
    AS_PUBLIC,
    absolute_url,
    ap_actor,
    normalize_ap_id,
    sanitize_remote_html,
)
from .notes import note_collections


def local_note_activity(note_id: str | None) -> FediActivity | None:
    """Return the latest non-deleted activity carrying a given Note.

    Only the two that carry one. A ``Delete`` names its target as a Tombstone
    under the same key, so without the type it would answer here — and the
    caller asking where a post is would be handed the notice of its removal.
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
        # The last segment of the address, which is what every server minting
        # an actor id out of a username puts there.
        name = urlparse(actor_id).path.rstrip("/").rsplit("/", 1)[-1].lstrip("@")
    return f"@{name}@{host}" if name and host else ""


def mentions_for(actor_ids) -> list:
    """Return the ``Mention`` tags that make an answer a notification.

    Addressing alone puts an answer in somebody's inbox. Mastodon builds the
    notification — and the "in reply to" line above it — out of these, so
    without them an answer arrives and is never shown to whoever it answers.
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
    """Return when the sender says this was written, in a timezone we can store."""
    published = parse_datetime(value or "")
    if published is None:
        return timezone.now()
    if published.tzinfo is None:
        return published.replace(tzinfo=UTC)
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
    if created:
        # An edit is the same answer moved, and nobody is told twice that they
        # were answered because the words changed.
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

    Off the row this server keeps for them rather than off the payload: the
    payload is theirs to write, and the row is what a signature has already been
    checked against.
    """
    return {
        "author_actor_id": remote_actor.id,
        "author_display_name": remote_actor.display_name or remote_actor.username,
        "author_username": remote_actor.username,
        "author_avatar_url": remote_actor.avatar_url or "",
        "author_profile_url": remote_actor.profile_url or remote_actor.id,
    }


def keep_answer_in_thread(remote_actor, obj: dict) -> FediReply | None:
    """File a followed account's answer under the post it answers, when we hold it.

    :func:`ingest_reply` takes the answers addressed to this server. This takes
    the other half: an account somebody here follows answering a post that is
    not ours but that this server holds a copy of. Such an answer used to be
    kept as a post and as nothing else, so the page of the post it answers said
    nobody had answered while the answer sat two tables away.

    Only ever reached for an account somebody here follows, and that is what
    makes it safe. Keyed on nothing but ``inReplyTo``, an open door would let any
    server hang rows under any post by claiming to answer it.

    Nobody is told. A conversation between two accounts elsewhere is not a
    notification for a member here, and raising one would subscribe them to
    every exchange the people they follow have.
    """
    ap_id = normalize_ap_id(obj.get("id") or "")
    in_reply_to = normalize_ap_id(obj.get("inReplyTo") or "")
    if not ap_id or not in_reply_to:
        return None

    above = FediReply.objects.filter(ap_id=in_reply_to).first()
    if above is not None:
        parent, parent_note_id, depth = above.parent, above.parent_note_id, (above.depth or 1) + 1
    else:
        parent = local_note_activity(in_reply_to)
        if parent is None and not _post_here(in_reply_to):
            # A conversation this server holds no part of. The answer keeps its
            # own card, and the line above it says what it answers instead —
            # see :mod:`fedi.answers`.
            return None
        parent_note_id, depth = in_reply_to, 1

    reply, created = FediReply.objects.update_or_create(
        ap_id=ap_id,
        defaults={
            "parent": parent,
            "parent_note_id": parent_note_id,
            "parent_reply": above,
            "parent_reply_ap_id": above.ap_id if above else "",
            "depth": depth,
            "content_html": sanitize_remote_html(obj.get("content") or ""),
            "in_reply_to": in_reply_to,
            "conversation": obj.get("conversation") or "",
            "published": _published_at(obj.get("published")),
            "raw": obj,
            **_peer_brief(remote_actor),
        },
    )
    # Said once. An outbox is walked again and again, and every walk stores the
    # same answers; only the first of them is news.
    if created:
        log_evt(
            "reply.filed",
            object_id=ap_id,
            remote_actor=remote_actor.id,
            parent_note_id=parent_note_id,
            depth=depth,
        )
    return reply


# What one answer may hold. Long enough for anything anybody means to say
# under a film, short enough that a thread stays a thread.
MAX_REPLY_CHARS = 2000


def _as_html(text: str) -> str:
    """Turn what somebody typed into the markup a peer will render.

    Escaped first and marked up after, so a reply containing tags is read as
    the words it is and not as the tags it names.
    """
    lines = escape(text.strip()).split("\n")
    return "".join(f"<p>{line}</p>" for line in lines if line.strip())


def post_reply(actor, parent_note_id: str, text: str, *, parent_reply=None) -> FediReply | None:
    """Answer a post, from one of this server's own accounts.

    Kept as a :class:`FediReply` beside the answers peers send us — one table
    holds a thread, whoever wrote which part of it — and published as the
    ``Create`` the answer has to be to reach the server the post came from.

    Public, and said so the way every other post this server sends says it:
    the public collection in ``to``, and in ``cc`` the followers and the people
    the answer names. Written the other way round — the person answered in
    ``to``, the public collection behind it — it is what Mastodon calls
    unlisted, which no third server ever shows.
    """
    text = (text or "").strip()[:MAX_REPLY_CHARS]
    parent_note_id = normalize_ap_id(parent_note_id or "")
    if not text or not parent_note_id:
        return None

    from .reactions import answerable, author_of, known_post, minted_id

    # An answer goes out to everyone, so it answers only what everyone may
    # read: one to a post for its author's followers, or to a message, would
    # publish a conversation its author kept to a few.
    post = known_post(parent_note_id, reader=actor)
    if post is None or not answerable(parent_note_id):
        return None
    if parent_reply is not None and not answerable(parent_reply.ap_id):
        return None
    thread_author = author_of(post)
    # Whoever wrote the thing actually being answered, which stops being the
    # thread's owner as soon as an answer answers another answer. Addressing
    # the owner and not them was an answer the person it replied to never got.
    answered = parent_reply.author_actor_id if parent_reply else thread_author

    now = timezone.now().isoformat()
    note_uuid = uuid4()
    note_id = absolute_url(reverse("note_object", args=[note_uuid]))
    # As the peer spelled it: their server looks the post up by that string,
    # and an answer's row is keyed the normalized way too, with the note it
    # came in as kept beside it.
    in_reply_to = (
        minted_id(parent_reply.raw or {}, parent_reply.ap_id)
        if parent_reply
        else minted_id(post, parent_note_id)
    )
    audience = [answered] if answered else []
    # The thread's owner still hears about it, one row down: it is their post
    # the conversation hangs from.
    onlookers = [thread_author] if thread_author and thread_author != answered else []
    # Everyone the answer names, in the order they are owed it: the person it
    # answers first, since that is who the mentions read for.
    named = [*audience, *onlookers]
    to = [AS_PUBLIC]
    cc = [actor.followers_url, *named]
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
        "published": now,
        # An answer is a note like any other: it can be liked, boosted, and
        # answered in its turn, and it has to say where each of those lives.
        **note_collections(note_uuid),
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
    # Recorded even though nothing here reads it back: it is what the outbox
    # serves, and what a peer walking our history sees the answer in.
    published = FediActivity.objects.create(
        actor=actor,
        ap_id=activity_id,
        type="Create",
        payload=payload,
        visibility="public",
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
    # Told here and not at the inbox: an answer between two accounts of this
    # server never leaves the process, so the delivery below skips them both and
    # there is no arrival for anything to be read off.
    from notifications import services as notify

    notify.replied(reply, notify.local_brief(actor.user))

    from ..tasks import _queue, send_to_actor
    from ..utils import enqueue_fanout
    from ..utils_remote import is_local_iri

    # Our followers, the same way they hear about a film. A post addressed to
    # the public collection and delivered to one account is public to that one
    # account: the addressing above only says who may read it, and this is what
    # puts it anywhere it can be read.
    enqueue_fanout(published)
    # The accounts the answer names, minus the ones the fanout has already
    # reached: an account of ours needs no delivery either, the answer is
    # already in the table its own pages are drawn from.
    delivered = set(
        actor.followers.filter(state=FediFollower.ACCEPTED).values_list(
            "remote_actor_id", flat=True
        )
    )
    for target in dict.fromkeys(named):
        if target and target not in delivered and not is_local_iri(target):
            _queue(send_to_actor, actor.id, target, payload)
    return reply


def withdraw_reply(actor, reply) -> bool:
    """Take back an answer one of our own accounts wrote (ActivityPub §6.4).

    The other direction from :func:`forget_reply`, which is a peer telling us
    they took theirs back. Only the author's own, and only ours: an answer a
    peer sent here is theirs, and their server is the one that gets to say so.

    Tombstoned rather than deleted outright, the way an answer a peer withdraws
    is: a thread keeps its shape, and the same Delete arriving back at us finds
    something to be about.
    """
    if reply is None or reply.author_actor_id != actor.actor_id:
        return False
    if reply.deleted_at is not None:
        # Two taps on a slow phone are two requests, and the words are already
        # gone. Saying so again is not an error.
        return True

    now = timezone.now()
    reply.deleted_at = now
    reply.save(update_fields=["deleted_at", "updated_at"])

    # The Create that published it is what a peer walking our outbox reads.
    # Left standing it would go on serving the words we have just taken back.
    published = local_note_activity(reply.ap_id)
    if published is not None:
        published.deleted_at = now
        published.save(update_fields=["deleted_at", "updated_at"])

    from ..utils_remote import is_local_iri

    # Told to whoever we told about the answer in the first place, read off the
    # answer itself rather than worked out a second time — the person answered
    # and the owner of the thread are not always the same account, and only one
    # of them used to hear that the words were gone. Our own followers are
    # named there too, and they are a collection rather than an inbox: the
    # fanout below is how they hear it.
    told = [name for name in addressed_by(reply.raw) if name != actor.followers_url]
    payload = {
        "@context": AP_CONTEXT,
        "id": absolute_url(reverse("activity", args=[uuid4()])),
        "type": "Delete",
        "actor": ap_actor(actor),
        "object": {"id": reply.ap_id, "type": "Tombstone"},
        # Said as publicly as the answer it takes back, or the servers shown
        # the words are not the servers told they are gone.
        "to": [AS_PUBLIC],
        "cc": [actor.followers_url, *told],
    }
    withdrawal = FediActivity.objects.create(
        actor=actor,
        ap_id=payload["id"],
        type="Delete",
        payload=payload,
        visibility="public",
    )
    log_evt(
        "reply.withdrawn",
        object_id=reply.ap_id,
        parent_note_id=reply.parent_note_id,
    )
    forget_notifications_of(reply.ap_id)
    from ..tasks import _queue, send_to_actor
    from ..utils import enqueue_fanout

    enqueue_fanout(withdrawal)
    delivered = set(
        actor.followers.filter(state=FediFollower.ACCEPTED).values_list(
            "remote_actor_id", flat=True
        )
    )
    for target in told:
        if target not in delivered and not is_local_iri(target):
            _queue(send_to_actor, actor.id, target, payload)
    return True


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
    forget_notifications_of(reply.ap_id)
    return True


def forget_notifications_of(ap_id: str) -> None:
    """Drop what an answer that no longer exists put on somebody's page.

    Both directions: the line saying it was written, and any line about
    something put on it — an answer is a post, and can be liked like one.
    """
    from notifications import services as notify

    notify.forget_event(ap_id)
    notify.forget_post(ap_id)
