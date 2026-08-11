"""Read helpers shared by the views that display federation state."""

from __future__ import annotations

import hashlib
from datetime import timedelta

from django.utils import timezone

from fedi.models import FediFollowing

# How long a pending request keeps refreshing itself before the page gives up
# and waits for the member to come back. An Accept normally lands in seconds;
# a locked account can sit pending for days and must not poll forever.
FOLLOW_SETTLE_SECONDS = 120


def panel_id_for(target_actor_id: str) -> str:
    """Return the DOM id of the button that acts on ``target_actor_id``.

    A page may carry one button per account, and HTMX swaps whatever the id
    selects: sharing a single id would redraw the first row whichever one the
    reader clicked. Deriving it from the target also keeps the id stable across
    the reply to the POST, which is rendered by a different view.
    """
    digest = hashlib.blake2s(target_actor_id.encode("utf-8"), digest_size=6).hexdigest()
    return f"follow-{digest}"


def following_for(viewer, target_actor_id: str) -> FediFollowing | None:
    """Return ``viewer``'s relationship row towards ``target_actor_id``."""
    if viewer is None or not viewer.is_authenticated or not target_actor_id:
        return None
    actor = getattr(viewer, "fediactor", None)
    if actor is None:
        return None
    return actor.following.filter(remote_actor_id=target_actor_id).first()


def follow_panel(
    viewer,
    target_actor_id: str,
    *,
    follow_url: str,
    unfollow_url: str,
    state_url: str,
    handle: str = "",
    next_url: str = "",
) -> dict:
    """Return the context the follow button needs to render its three states."""
    following = following_for(viewer, target_actor_id)
    state = following.state if following else None
    is_pending = state == FediFollowing.PENDING
    settling = False
    if is_pending:
        settling = following.created_at > timezone.now() - timedelta(
            seconds=FOLLOW_SETTLE_SECONDS
        )
    return {
        "panel_id": panel_id_for(target_actor_id),
        "state": state,
        "is_following": state == FediFollowing.ACCEPTED,
        "is_pending": is_pending,
        "is_settling": settling,
        "last_error": following.last_error if following else "",
        "follow_url": follow_url,
        "unfollow_url": unfollow_url,
        "state_url": state_url,
        "handle": handle,
        "next_url": next_url,
        "can_act": viewer is not None and viewer.is_authenticated,
    }
