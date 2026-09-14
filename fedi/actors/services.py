from __future__ import annotations

import uuid
from urllib.parse import urlparse

from django.conf import settings
from django.db import transaction

from fedi.models import FediActor, FediFollower, FediFollowing
from fedi.tasks import backfill_posts, send_follow, send_undo_follow


def _is_local(actor_id: str) -> bool:
    """Return True if ``actor_id`` belongs to the local instance."""
    domain = urlparse(settings.ACTIVITYPUB_DOMAIN).hostname
    return urlparse(actor_id).hostname == domain


@transaction.atomic
def create_following(actor: FediActor, target_actor_id: str) -> FediFollowing | None:
    """Follow ``target_actor_id`` on behalf of ``actor``.

    Handles both local and remote follows. When the target actor is local the
    relationship is created immediately with state ``accepted`` on both
    :class:`~fedi.models.FediFollowing` and :class:`~fedi.models.FediFollower`.
    Remote follows record the request first and hand the ``Follow`` to a worker,
    staying ``pending`` until an ``Accept`` comes back (ActivityPub §7.1
    *Following*).

    Returns ``None`` when that account has blocked this one: their server has
    already said it will carry nothing between the two, so sending the Follow
    would leave a request pending against an answer that is never coming.
    """
    from fedi.services.profiles import blocks

    if blocks(actor, target_actor_id):
        return None

    if _is_local(target_actor_id):
        target = FediActor.objects.get(actor_id=target_actor_id)
        following, _ = FediFollowing.objects.get_or_create(
            actor=actor,
            remote_actor_id=target_actor_id,
            defaults={"state": FediFollowing.ACCEPTED},
        )
        following.state = FediFollowing.ACCEPTED
        following.last_error = ""
        following.save(update_fields=["state", "last_error", "updated_at"])

        follower, _ = FediFollower.objects.get_or_create(
            actor=target,
            remote_actor_id=actor.actor_id,
            defaults={"inbox": actor.inbox_url, "state": FediFollower.ACCEPTED},
        )
        follower.inbox = actor.inbox_url
        follower.state = FediFollower.ACCEPTED
        follower.save(update_fields=["inbox", "state"])

        from notifications import services as notify

        # Nothing is delivered between two accounts of this server, so this is
        # the only place the person being followed can be told about it.
        notify.followed(target.user, notify.local_brief(actor.user))

        try:
            backfill_posts(follower.id)
        except Exception:
            pass
        return following

    # The id is minted once and reused across retries, because the Undo that may
    # follow has to reference this exact Follow (ActivityPub §6.10). It is
    # written as the row is born, so that two clicks landing together — one
    # creating the row, one finding it — send the peer the same Follow rather
    # than two bearing different ids, of which an Undo could only ever name one.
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
    """Unfollow ``target_actor_id`` on behalf of ``actor``.

    Drops the local relationship at once — whether it was accepted or still
    pending — and lets a worker deliver the ``Undo`` of the original ``Follow``
    as specified in ActivityPub §6.10 *Undo* and §7.12 *Unfollow*. For local
    targets the reciprocal :class:`~fedi.models.FediFollower` goes too.
    """

    if _is_local(target_actor_id):
        FediFollowing.objects.filter(actor=actor, remote_actor_id=target_actor_id).delete()
        target = FediActor.objects.filter(actor_id=target_actor_id).first()
        if target:
            FediFollower.objects.filter(actor=target, remote_actor_id=actor.actor_id).delete()
        return

    following = FediFollowing.objects.filter(actor=actor, remote_actor_id=target_actor_id).first()
    if following is None:
        return

    follow_ap_id = following.follow_ap_id
    actor_id = actor.id
    following.delete()

    if not follow_ap_id:
        # Nothing to undo: the Follow never got an id, so the remote server
        # cannot have a matching request.
        return
    transaction.on_commit(lambda: send_undo_follow.delay(actor_id, target_actor_id, follow_ap_id))
