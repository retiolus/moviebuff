"""Accounts kept apart: a peer who blocked one of ours.

ActivityPub §7.5 makes a ``Block`` a statement and not a request: the server
that sends one will carry nothing between the two accounts again, and the
relationship goes in both directions at once.
"""

from __future__ import annotations

from fedi.models import FediBlock, FediFollower, FediFollowing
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


def blocks(actor, remote_actor_id: str) -> bool:
    """Return whether that account has blocked this one."""
    if actor is None or not remote_actor_id:
        return False
    return FediBlock.objects.filter(actor=actor, remote_actor_id=remote_actor_id).exists()
