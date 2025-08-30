from __future__ import annotations

import uuid
from urllib.parse import urlparse

from django.conf import settings
from django.db import transaction

from fedi.models import FediActor, FediFollower, FediFollowing
from fedi.utils import fetch_actor, post_activity, ap_actor
from fedi.tasks import backfill_posts


def _is_local(actor_id: str) -> bool:
    """Return True if ``actor_id`` belongs to the local instance."""
    domain = urlparse(settings.ACTIVITYPUB_DOMAIN).hostname
    return urlparse(actor_id).hostname == domain

@transaction.atomic
def create_following(actor: FediActor, target_actor_id: str) -> FediFollowing:
    """Follow ``target_actor_id`` on behalf of ``actor``.

    Handles both local and remote follows. When the target actor is local the
    relationship is created immediately with state ``accepted`` on both
    :class:`~fedi.models.FediFollowing` and :class:`~fedi.models.FediFollower`.
    Remote follows send a ``Follow`` activity and remain ``pending`` until an
    ``Accept`` is received (ActivityPub §7.1 *Following*).
    """

    if _is_local(target_actor_id):
        target = FediActor.objects.get(actor_id=target_actor_id)
        following, _ = FediFollowing.objects.get_or_create(
            actor=actor,
            remote_actor_id=target_actor_id,
            defaults={"state": FediFollowing.ACCEPTED},
        )
        following.state = FediFollowing.ACCEPTED
        following.save(update_fields=["state"])

        follower, _ = FediFollower.objects.get_or_create(
            actor=target,
            remote_actor_id=actor.actor_id,
            defaults={"inbox": actor.inbox_url, "state": FediFollower.ACCEPTED},
        )
        follower.inbox = actor.inbox_url
        follower.state = FediFollower.ACCEPTED
        follower.save(update_fields=["inbox", "state"])

        try:
            backfill_posts(follower.id)
        except Exception:
            pass
        return following

    data = fetch_actor(target_actor_id)
    inbox_url = data.get("inbox") or data.get("endpoints", {}).get("sharedInbox") or ""

    following, _ = FediFollowing.objects.get_or_create(
        actor=actor, remote_actor_id=target_actor_id
    )
    following.state = FediFollowing.PENDING

    follow = {
        "@context": ["https://www.w3.org/ns/activitystreams"],
        "id": f"{actor.actor_id}/follows/{uuid.uuid4()}",
        "type": "Follow",
        "actor": ap_actor(actor),
        "object": target_actor_id,
    }
    following.follow_ap_id = follow["id"]
    following.save(update_fields=["state", "follow_ap_id"])

    if inbox_url:
        post_activity(actor, inbox_url, follow)
    return following


def delete_following(actor: FediActor, target_actor_id: str) -> None:
    """Unfollow ``target_actor_id`` on behalf of ``actor``.

    For local targets the reciprocal :class:`~fedi.models.FediFollower` and
    :class:`~fedi.models.FediFollowing` rows are removed immediately. For
    remote actors an ``Undo`` of the original ``Follow`` is sent as specified
    in ActivityPub §6.10 *Undo* and §7.12 *Unfollow*.
    """

    if _is_local(target_actor_id):
        FediFollowing.objects.filter(
            actor=actor, remote_actor_id=target_actor_id
        ).delete()
        target = FediActor.objects.filter(actor_id=target_actor_id).first()
        if target:
            FediFollower.objects.filter(
                actor=target, remote_actor_id=actor.actor_id
            ).delete()
        return

    try:
        following = FediFollowing.objects.get(
            actor=actor, remote_actor_id=target_actor_id
        )
    except FediFollowing.DoesNotExist:
        return
    follow_id = following.follow_ap_id

    data = fetch_actor(target_actor_id)
    inbox_url = data.get("inbox") or data.get("endpoints", {}).get("sharedInbox") or ""
    if not inbox_url or not follow_id:
        return

    undo = {
        "@context": ["https://www.w3.org/ns/activitystreams"],
        "id": f"{actor.actor_id}/activities/{uuid.uuid4()}",
        "type": "Undo",
        "actor": ap_actor(actor),
        "object": {
            "id": follow_id,
            "type": "Follow",
            "actor": ap_actor(actor),
            "object": target_actor_id,
        },
    }
    post_activity(actor, inbox_url, undo)
    following.delete()
