"""Accounts kept apart: blocks either way, and mutes.

ActivityPub §7.5 makes a ``Block`` a statement and not a request: the server
that sends one will carry nothing between the two accounts again, and the
relationship goes in both directions at once. That holds whichever side sent it,
so a block one of ours makes and a block a peer sends us are read the same way.

A mute is the quiet half of it. Nothing is cut and nobody is told: an account is
only kept off one member's pages and out of their notifications.
"""

from __future__ import annotations

import uuid

from django.contrib.auth.base_user import AbstractBaseUser
from django.contrib.auth.models import AnonymousUser
from django.db import transaction
from django.db.models import Q, QuerySet

from fedi.models import (
    FediActor,
    FediBlock,
    FediBlocking,
    FediFollower,
    FediFollowing,
    FediMute,
    off_the_blocked_domains,
    out_of_sight,
)
from fedi.services.domains import is_suspended
from fedi.utils import AP_CONTEXT, actor_spellings, ap_actor, same_actor
from fedi.utils_actor import actor_of
from fedi.utils_remote import is_local_iri
from moviebuff.logs import log_evt


def record_block(actor, remote_actor_id: str) -> bool:
    """Take in a peer blocking one of ours (ActivityPub §7.5).

    A Block is the other server saying it will carry nothing between the two
    again, so the relationship goes in both directions at once: they no longer
    receive what our member posts, and our member no longer receives theirs.
    The row is what remains, so a follow sent afterwards is refused here rather
    than left pending against a server that will never answer it.

    It is never answered. A Block is a statement, not a request.
    """
    if actor is None or not remote_actor_id:
        return False
    FediBlock.objects.get_or_create(actor=actor, remote_actor_id=remote_actor_id)
    FediFollower.objects.filter(actor=actor, remote_actor_id=remote_actor_id).delete()
    FediFollowing.objects.filter(actor=actor, remote_actor_id=remote_actor_id).delete()
    # A request they had sent goes with the rest: there is nothing left to answer.
    from notifications import services as notify

    notify.forget_request(actor.user, remote_actor_id)
    log_evt("block.recorded", actor_id=actor.actor_id, remote_actor=remote_actor_id)
    return True


def lift_block(actor, remote_actor_id: str) -> bool:
    """Drop a block a peer has taken back. The follows do not come back with it."""
    if actor is None or not remote_actor_id:
        return False
    removed, _ = FediBlock.objects.filter(actor=actor, remote_actor_id=remote_actor_id).delete()
    if removed:
        log_evt("block.lifted", actor_id=actor.actor_id, remote_actor=remote_actor_id)
    return bool(removed)


def kept_apart(actor, other_id: str) -> bool:
    """Return whether a block stands between ``actor`` and that account, either way.

    Whoever made it, neither may follow, answer, like or boost the other.
    """
    return _between(actor, other_id, muted_too=False)


def kept_from(actor, other_id: str) -> bool:
    """Return whether ``actor`` is not to be shown that account: kept apart, or muted."""
    return _between(actor, other_id, muted_too=True)


def reads_nothing_of(actor, reader: str | None) -> bool:
    """Whether a peer reading as ``reader`` is refused everything ``actor`` publishes.

    A block either way, or the reader's server suspended, open posts included —
    Mastodon refuses a verified signed fetch by an account its author blocks; a
    block here keeps the two apart whichever side made it. A read nobody signed is not asked,
    and still reads what is open: a block keeps an account's server from fetching
    on its behalf, not the open web.
    """
    if not reader:
        return False
    return is_suspended(reader) or kept_apart(actor, reader)


def _between(actor, other_id: str, *, muted_too: bool) -> bool:
    """One query for whether anything keeps the two apart: it is asked on every notification."""
    if actor is None or not other_id:
        return False
    # Either spelling, as same_actor reads them: a slash more is the same account.
    spellings = actor_spellings(other_id)
    standing = (
        Q(blocks__remote_actor_id__in=spellings)
        | Q(blocked_by__remote_actor_id__in=spellings)
        | Q(
            actor_id__in=FediBlocking.objects.filter(actor__actor_id__in=spellings).values(
                "remote_actor_id"
            )
        )
    )
    if muted_too:
        standing |= Q(mutes__remote_actor_id__in=spellings)
    return FediActor.objects.filter(pk=actor.pk).filter(standing).exists()


@transaction.atomic
def block(actor: FediActor, target_actor_id: str) -> FediBlocking | None:
    """Block an account on behalf of ``actor``. Returns the block, or ``None`` for oneself.

    Every follow between the two ends, a request either way included: ours is
    taken back with an ``Undo``, theirs refused with a ``Reject``, which every
    server reads whether or not it knows what a ``Block`` is. A peer is then sent
    the ``Block`` itself, so its server stops showing them our member's posts.
    What they had raised in our member's notifications goes too.
    """
    if not target_actor_id or same_actor(target_actor_id, actor.actor_id):
        return None
    local = is_local_iri(target_actor_id)
    blocking, made = FediBlocking.objects.get_or_create(
        actor=actor,
        remote_actor_id=target_actor_id,
        defaults={"block_ap_id": "" if local else f"{actor.actor_id}/blocks/{uuid.uuid4()}"},
    )
    if not made:
        return blocking

    from fedi.actors.services import delete_following, turn_away
    from notifications import services as notify

    delete_following(actor, target_actor_id)
    turn_away(actor, target_actor_id)
    notify.forget_actor_for(actor.user, target_actor_id)
    log_evt("block.made", actor_id=actor.actor_id, remote_actor=target_actor_id)
    if not local:
        _tell(actor, target_actor_id, _block_payload(actor, blocking))
    return blocking


@transaction.atomic
def unblock(actor: FediActor, target_actor_id: str) -> bool:
    """Lift a block ``actor`` made. Returns whether there was one.

    A peer is sent the ``Undo`` of the ``Block`` it was sent. The follows the
    block ended do not come back: each side asks again if it wants to.
    """
    blocking = actor.blocks.filter(remote_actor_id=target_actor_id).first()
    if blocking is None:
        return False
    blocking.delete()
    log_evt("block.unmade", actor_id=actor.actor_id, remote_actor=target_actor_id)
    if blocking.block_ap_id:
        _tell(
            actor,
            target_actor_id,
            {
                "@context": AP_CONTEXT,
                "id": f"{actor.actor_id}/activities/{uuid.uuid4()}",
                "type": "Undo",
                "actor": ap_actor(actor),
                "object": _block_payload(actor, blocking, context=False),
            },
        )
    return True


def mute(actor: FediActor, target_actor_id: str) -> FediMute | None:
    """Mute an account on behalf of ``actor``. Returns the mute, or ``None`` for oneself."""
    if not target_actor_id or same_actor(target_actor_id, actor.actor_id):
        return None
    muted, _ = FediMute.objects.get_or_create(actor=actor, remote_actor_id=target_actor_id)
    return muted


def unmute(actor: FediActor, target_actor_id: str) -> bool:
    """Hear from an account again. Returns whether it had been muted."""
    removed, _ = actor.mutes.filter(remote_actor_id=target_actor_id).delete()
    return bool(removed)


def _block_payload(actor: FediActor, blocking: FediBlocking, *, context: bool = True) -> dict:
    """The ``Block`` a peer is sent, and that the ``Undo`` lifting it names."""
    payload = {
        "id": blocking.block_ap_id,
        "type": "Block",
        "actor": ap_actor(actor),
        "object": blocking.remote_actor_id,
    }
    return {"@context": AP_CONTEXT, **payload} if context else payload


def _tell(actor: FediActor, target_actor_id: str, payload: dict) -> None:
    """Deliver to the blocked account alone, once the block is in the database."""
    from fedi.tasks import _queue, send_to_actor

    actor_id = actor.id
    transaction.on_commit(lambda: _queue(send_to_actor, actor_id, target_actor_id, payload))


def unseen_by(
    qs: QuerySet,
    user: AbstractBaseUser | AnonymousUser | None,
    *fields: str,
    widely: bool = False,
) -> QuerySet:
    """Narrow ``qs`` to rows naming, in none of ``fields``, an account kept from ``user``.

    Blocked or muted by them, or blocking them (:func:`fedi.models.out_of_sight`);
    and, for anybody, an account the moderators keep away, on its own or with its
    server (:func:`fedi.models.off_the_blocked_domains`, whose ``widely`` this
    passes on).
    """
    actor = actor_of(user)
    for field in fields:
        if actor is not None:
            qs = qs.exclude(out_of_sight(actor, field))
        kept_off = off_the_blocked_domains(actor, field, widely=widely)
        if kept_off is not None:
            qs = qs.exclude(kept_off)
    return qs
