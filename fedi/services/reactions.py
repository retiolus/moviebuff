"""What one of this server's accounts puts on a post: a Like, or a boost of it.

The other direction from :mod:`fedi.services.peer_reactions`, which stores what peers
put on ours. The two meet on a card, where a number is both of them added up.

A reaction is only ever put on a post this server already holds — one of ours, or a
peer's that reached us. Anything else and a form field would be telling the
server which address to sign a request to, which is not a favour anybody should
be able to ask of it. And only on one the account may read: holding a post for
the followers of its author is not a licence to like or boost it for somebody else.

A boost publishes, so only a post written for everyone is boosted — as on
Mastodon, which refuses an Announce of anything narrower. A Like goes to the
author alone and widens nothing.
"""

from __future__ import annotations

import uuid

from django.db import IntegrityError, transaction
from django.utils import timezone

from moviebuff.logs import log_evt
from moviebuff.visibility import may_read_ours

from ..audience import (
    AS_PUBLIC,
    OPEN_VISIBILITIES,
    Visibility,
    is_listed,
    narrower,
    reach_of,
    standing_for,
)
from ..models import FediActivity, FediActor, FediReaction, FediRemoteActivity, FediReply
from ..selectors import may_read_post
from ..utils import ap_actor, normalize_ap_id, save_activity
from ..utils_remote import is_local_iri
from .blocks import kept_apart
from .replies import local_note_activity

AS2 = "https://www.w3.org/ns/activitystreams"


def _holding(note_id: str):
    """Return the row this server holds a post as, and the post, or ``(None, None)``.

    An answer is a post too. One of ours is stored as an activity like any
    other and is found first; a peer's is held as a reply and nowhere else, so
    without the last look a thread could be read here and not liked or boosted.
    """
    note_id = normalize_ap_id(note_id or "")
    if not note_id:
        return None, None
    if is_local_iri(note_id):
        row = local_note_activity(note_id)
    else:
        row = FediRemoteActivity.objects.filter(object_id=note_id).order_by("-created_at").first()
    obj = row.payload.get("object") if row else None
    if not isinstance(obj, dict):
        row = FediReply.objects.filter(ap_id=note_id, deleted_at__isnull=True).first()
        obj = row.raw if row else None
    return (row, obj) if isinstance(obj, dict) else (None, None)


def held_post(note_id: str) -> dict | None:
    """Return a post this server holds, or ``None`` when it has never seen one.

    Whoever may read it: what takes a reaction back, which an account that has
    since stopped following the author must still be able to do.
    """
    return _holding(note_id)[1]


def held_post_and_reach(note_id: str) -> tuple[dict | None, str]:
    """Return a post this server holds and who it was written for, whoever may read it.

    What a report keeps a copy of: the moderators read what was reported, even
    a post kept to its author's followers.
    """
    row, obj = _holding(note_id)
    return obj, (_reach(row) if row is not None else "")


def known_post(note_id: str, *, reader: FediActor | None) -> dict | None:
    """Return a post this server holds and ``reader`` may read, or ``None``.

    What keeps a reaction from naming an address of the caller's choosing, and
    an account from answering, liking or boosting one it is kept apart from.
    ``reader`` is this server's :class:`FediActor` for whoever acts, or
    ``None`` for nobody in particular.
    """
    row, obj = _holding(note_id)
    if row is None or kept_apart(reader, author_of(obj)):
        return None
    user = getattr(reader, "user", None)
    if isinstance(row, FediActivity) and not may_read_ours(user, row):
        return None
    if isinstance(row, FediRemoteActivity) and not may_read_post(user, row):
        return None
    if (
        isinstance(row, FediReply)
        and not FediReply.objects.readable_by(reader).filter(pk=row.pk).exists()
    ):
        return None
    return obj


def _reach(row) -> str:
    """Who a held post was written for, in the four degrees a post of ours takes."""
    if isinstance(row, FediActivity):
        return standing_for(row.visibility)
    if isinstance(row, FediRemoteActivity):
        return reach_of(row.audience, listed=row.listed)
    if isinstance(row, FediReply):
        return reach_of(row.audience, listed=is_listed({"object": row.raw or {}}))
    return Visibility.DIRECT


class NotOpenToAll(Exception):
    """A boost asked of a post not written for everyone: a boost publishes it to everyone."""


def open_to_all(note_id: str) -> bool:
    """Whether a post this server holds was written for everyone, unlisted or not.

    What a boost is kept to: it publishes the post to everyone.
    """
    row, _obj = _holding(note_id)
    return row is not None and _reach(row) in OPEN_VISIBILITIES


def reply_cap(note_id: str) -> str:
    """Return the widest an answer to a post may be: the post's own reach.

    Narrowed again by the post its thread hangs from when it is an answer
    itself. An answer never reaches wider than what it answers, so a
    conversation kept to a few stays with them.
    """
    row, _obj = _holding(note_id)
    if row is None:
        return Visibility.DIRECT
    cap = _reach(row)
    root = (
        FediReply.objects.filter(ap_id=normalize_ap_id(note_id))
        .values_list("parent_note_id", flat=True)
        .first()
    )
    if root:
        held_root, _ = _holding(root)
        if held_root is not None:
            cap = narrower(cap, _reach(held_root))
    return cap


def minted_id(post: dict, note_id: str) -> str:
    """Return the address a post was published under, as its server spelled it.

    What goes back on the wire. The tables are keyed on the normalized spelling
    (``note_id_of`` in fedi/models.py), but a Like or an answer is read by the
    server that minted the post, which looks its post up by the exact string it
    minted — a NeoDB server spells its ids with a slash on the end, and one
    without it names nothing there.
    """
    found = post.get("id")
    return found if isinstance(found, str) and found else note_id


def author_of(post: dict) -> str:
    """Return the account a post is attributed to, as its IRI."""
    attributed = post.get("attributedTo")
    if isinstance(attributed, str):
        return attributed
    # Some servers embed the actor document rather than naming it.
    if isinstance(attributed, dict) and isinstance(attributed.get("id"), str):
        return attributed["id"]
    return ""


def _like_id(actor) -> str:
    """A Like's id, spelled the way the rest of the fediverse spells one.

    A fragment of the actor document, which is what Mastodon mints and what
    peers send us: the id has to be stable and unique so an Undo can name it,
    and it is never fetched on its own.
    """
    return f"{actor.actor_id}#likes/{uuid.uuid4()}"


def _like_payload(actor, reaction_ap_id: str, note_id: str, author: str) -> dict:
    """A Like is addressed to the one account it concerns and to nobody else."""
    payload = {
        "@context": [AS2],
        "id": reaction_ap_id,
        "type": "Like",
        "actor": ap_actor(actor),
        "object": note_id,
    }
    if author:
        payload["to"] = [author]
    return payload


def _announce_payload(actor, note_id: str, author: str) -> dict:
    """A boost is a post of its own: public, and addressed to our followers.

    ``published`` is not decoration — a server given an Announce with no time on
    it has nowhere to put it in a timeline.
    """
    cc = [actor.followers_url]
    if author:
        cc.append(author)
    return {
        "type": "Announce",
        "object": note_id,
        "published": timezone.now().isoformat(),
        "to": [AS_PUBLIC],
        "cc": cc,
    }


def _undo_payload(actor, kind: str, reaction_ap_id: str, note_id: str, author: str) -> dict:
    """Take a reaction back, naming the activity that made it (ActivityPub §7.12)."""
    payload = {
        "@context": [AS2],
        "id": f"{actor.actor_id}/activities/{uuid.uuid4()}",
        "type": "Undo",
        "actor": ap_actor(actor),
        "object": {
            "id": reaction_ap_id,
            "type": kind,
            "actor": ap_actor(actor),
            "object": note_id,
        },
    }
    if kind == FediReaction.ANNOUNCE:
        payload["to"] = [AS_PUBLIC]
        payload["cc"] = [actor.followers_url]
    elif author:
        payload["to"] = [author]
    return payload


def put_reaction(actor, kind: str, note_id: str) -> FediReaction | None:
    """Record that this account liked or boosted a post, and send the reaction out.

    Returns the reaction, or ``None`` when the post is not one this server holds
    for this account; a boost of a post not written for everyone raises
    :class:`NotOpenToAll`. Liking or boosting something twice changes nothing and
    is not an error: two taps on a slow phone are two requests, and the second
    one still arrives.
    """
    post = known_post(note_id, reader=actor)
    if post is None:
        return None
    if kind == FediReaction.ANNOUNCE and not open_to_all(note_id):
        raise NotOpenToAll(note_id)
    note_id = normalize_ap_id(note_id)
    author = author_of(post)
    wire_id = minted_id(post, note_id)

    standing = FediReaction.objects.filter(actor=actor, kind=kind, object_id=note_id).first()
    if standing is not None:
        return standing

    with transaction.atomic():
        if kind == FediReaction.ANNOUNCE:
            # A boost is published, so it goes out the way every post does and
            # reaches the followers through the same retrying delivery.
            activity = save_activity(actor, "Announce", _announce_payload(actor, wire_id, author))
            reaction_ap_id = activity.ap_id
        else:
            activity = None
            reaction_ap_id = _like_id(actor)
        try:
            reaction = FediReaction.objects.create(
                actor=actor,
                kind=kind,
                object_id=note_id,
                ap_id=reaction_ap_id,
                activity=activity,
            )
        except IntegrityError:
            # The other request got there first, and its reaction is the one that
            # stands. Whatever this one wrote goes with the rollback.
            transaction.set_rollback(True)
            return None

    log_evt("reaction.put", ap_type=kind, object_id=note_id)
    # Whoever wrote the post hears about it here when they are one of ours: the
    # delivery below is for peers, and an account on this server is deliberately
    # skipped by it.
    if is_local_iri(author):
        from notifications import services as notify

        notify.reacted(kind, note_id, notify.local_brief(actor.user), ap_id=reaction_ap_id)
    if activity is not None:
        _fanout(activity)
        # Whoever wrote the post is not necessarily one of our followers, and a
        # boost nobody tells them about is one they never hear of.
        _tell(actor, author, activity.payload)
    else:
        _tell(actor, author, _like_payload(actor, reaction_ap_id, wire_id, author))
    return reaction


def take_reaction(actor, kind: str, note_id: str) -> bool:
    """Take a reaction back. Returns whether there was one to take back."""
    note_id = normalize_ap_id(note_id or "")
    reaction = FediReaction.objects.filter(actor=actor, kind=kind, object_id=note_id).first()
    if reaction is None:
        return False

    post = held_post(note_id) or {}
    author = author_of(post)
    payload = _undo_payload(actor, kind, reaction.ap_id, minted_id(post, note_id), author)
    boosted = reaction.activity

    reaction.delete()
    log_evt("reaction.taken", ap_type=kind, object_id=note_id)
    from notifications import services as notify

    notify.forget_event(reaction.ap_id)

    if boosted is not None:
        # The boost was published, so its withdrawal is too, to the same people.
        boosted.deleted_at = timezone.now()
        boosted.save(update_fields=["deleted_at", "updated_at"])
        _fanout(save_activity(actor, "Undo", payload))
    _tell(actor, author, payload)
    return True


def _fanout(activity: FediActivity) -> None:
    from ..utils import enqueue_fanout

    enqueue_fanout(activity)


def _tell(actor, author: str, payload: dict) -> None:
    """Deliver an activity to the account that wrote the post, if it is a peer.

    An account of ours needs no delivery: the reaction is already in this server's
    tables, which is where its own pages read from.
    """
    if not author or is_local_iri(author):
        return
    from ..tasks import _queue, send_to_actor

    _queue(send_to_actor, actor.id, author, payload)
