from __future__ import annotations

import uuid
from urllib.parse import urlparse

from django.conf import settings
from django.db import transaction

from fedi.models import FediActor, FediDelivery, FediFollower, FediFollowing
from fedi.services.domains import is_suspended, kept_away
from fedi.tasks import answer_follow, asks_first, send_follow, send_undo_follow, start_reading
from notifications import services as notify


def _is_local(actor_id: str) -> bool:
    """Return True if ``actor_id`` belongs to the local instance."""
    domain = urlparse(settings.ACTIVITYPUB_DOMAIN).hostname
    return urlparse(actor_id).hostname == domain


@transaction.atomic
def create_following(actor: FediActor, target_actor_id: str) -> FediFollowing | None:
    """Follow ``target_actor_id`` on behalf of ``actor``.

    Returns ``None`` when a block or a suspension (account or server) stands between them.
    """
    from fedi.services.blocks import kept_apart

    if is_suspended(target_actor_id) or kept_apart(actor, target_actor_id):
        return None

    if _is_local(target_actor_id):
        target = FediActor.objects.get(actor_id=target_actor_id)
        follower, _ = FediFollower.objects.get_or_create(
            actor=target,
            remote_actor_id=actor.actor_id,
            defaults={"inbox": actor.inbox_url, "state": FediFollower.PENDING},
        )
        asked = asks_first(target, follower)
        follower.inbox = actor.inbox_url
        follower.state = FediFollower.PENDING if asked else FediFollower.ACCEPTED
        follower.save(update_fields=["inbox", "state"])

        following, _ = FediFollowing.objects.get_or_create(
            actor=actor, remote_actor_id=target_actor_id
        )
        following.state = FediFollowing.PENDING if asked else FediFollowing.ACCEPTED
        following.last_error = ""
        following.save(update_fields=["state", "last_error", "updated_at"])

        # Nothing is delivered between two accounts of this server, so only here can the target be
        # told.
        if asked:
            notify.follow_requested(target.user, notify.local_brief(actor.user))
        else:
            notify.followed(target.user, notify.local_brief(actor.user))
            start_reading(follower)
        return following

    # The id is minted once and reused: an Undo must name this exact Follow, even after two
    # simultaneous clicks.
    following, _ = FediFollowing.objects.get_or_create(
        actor=actor,
        remote_actor_id=target_actor_id,
        defaults={"follow_ap_id": f"{actor.actor_id}/follows/{uuid.uuid4()}"},
    )
    following.state = FediFollowing.PENDING
    following.last_error = ""
    if not following.follow_ap_id:
        following.follow_ap_id = f"{actor.actor_id}/follows/{uuid.uuid4()}"
    following.save(update_fields=["state", "follow_ap_id", "last_error", "updated_at"])

    following_id = following.id
    transaction.on_commit(lambda: send_follow.delay(following_id))
    return following


@transaction.atomic
def delete_following(actor: FediActor, target_actor_id: str) -> None:
    """Unfollow ``target_actor_id`` for ``actor``; a worker delivers the ``Undo``."""

    if _is_local(target_actor_id):
        FediFollowing.objects.filter(actor=actor, remote_actor_id=target_actor_id).delete()
        target = FediActor.objects.filter(actor_id=target_actor_id).first()
        if target:
            FediFollower.objects.filter(actor=target, remote_actor_id=actor.actor_id).delete()
            notify.forget_request(target.user, actor.actor_id)
        return

    following = FediFollowing.objects.filter(actor=actor, remote_actor_id=target_actor_id).first()
    if following is None:
        return

    follow_ap_id = following.follow_ap_id
    actor_id = actor.id
    following.delete()

    if not follow_ap_id:
        # Nothing to undo: a Follow with no id cannot have a matching remote request.
        return
    transaction.on_commit(lambda: send_undo_follow.delay(actor_id, target_actor_id, follow_ap_id))


@transaction.atomic
def accept_follower(actor: FediActor, follower_id: str) -> bool:
    """Let an account that asked to follow ``actor`` in. Returns whether one had asked.

    A peer is sent the ``Accept``; a local member is followed at once.
    """
    follower = (
        FediFollower.objects.select_for_update()
        .filter(actor=actor, remote_actor_id=follower_id, state=FediFollower.PENDING)
        .first()
    )
    if follower is None:
        return False
    follower.state = FediFollower.ACCEPTED
    follower.save(update_fields=["state", "updated_at"])
    notify.forget_request(actor.user, follower_id)
    if _is_local(follower_id):
        FediFollowing.objects.filter(
            actor__actor_id=follower_id, remote_actor_id=actor.actor_id
        ).update(state=FediFollowing.ACCEPTED)
        reader = FediActor.objects.filter(actor_id=follower_id).select_related("user").first()
        if reader is not None:
            notify.follow_accepted(reader.user, notify.local_brief(actor.user))
    else:
        answer_follow(actor, follower, "Accept")
    transaction.on_commit(lambda: start_reading(follower))
    return True


@transaction.atomic
def turn_away(actor: FediActor, follower_id: str, *, pending_only: bool = False) -> bool:
    """Refuse a request to follow ``actor``, or end a follow already accepted.

    Returns whether there was either; a refused peer asking again makes a new request.
    """
    states = [FediFollower.PENDING]
    if not pending_only:
        states.append(FediFollower.ACCEPTED)
    follower = (
        FediFollower.objects.select_for_update()
        .filter(actor=actor, remote_actor_id=follower_id, state__in=states)
        .first()
    )
    if follower is None:
        return False
    notify.forget_request(actor.user, follower_id)
    if _is_local(follower_id):
        FediFollowing.objects.filter(
            actor__actor_id=follower_id, remote_actor_id=actor.actor_id
        ).delete()
        follower.delete()
        return True
    follower.state = FediFollower.BLOCKED
    follower.save(update_fields=["state", "updated_at"])
    # Whatever still waits to reach them goes; the Reject queued below is what they are owed.
    follower.deliveries.filter(status__in=[FediDelivery.QUEUED, FediDelivery.FAILED]).update(
        status=FediDelivery.FAILED, last_error="Follower removed"
    )
    answer_follow(actor, follower, "Reject")
    return True


def accept_every_request(actor: FediActor) -> int:
    """Let in everyone waiting, except accounts of a server the moderators keep away."""
    waiting = actor.followers.filter(state=FediFollower.PENDING).values_list(
        "remote_actor_id", flat=True
    )
    return sum(
        accept_follower(actor, follower_id)
        for follower_id in list(waiting)
        if kept_away(follower_id) is None
    )
