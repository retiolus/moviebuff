"""A profile changed: ours to announce, or a peer's to take in.

ActivityPub §6.3: an ``Update`` carries the whole object and replaces the receiver's copy.
"""

from __future__ import annotations

from django.utils import timezone

from fedi.actors.document import actor_document
from fedi.keys import forget_keys, remember_published_key
from fedi.models import (
    FediFollower,
    FediFollowing,
    FediInboxActivity,
    FediLike,
    FediRemoteActor,
    FediReply,
    FediShare,
)
from fedi.utils import (
    actor_spellings,
    ap_actor,
    enqueue_fanout,
    forget_cached_actor,
    is_actor_type,
    same_actor,
    save_activity,
)
from fedi.utils_remote import display_name_in, peer_link
from moviebuff.logs import log_evt

# The parts of a profile other servers copy; changing anything else (language, specials) stays
# here and announcing it would tell followers about what they cannot see.
FEDERATED_FIELDS = frozenset(
    {
        "display_name",
        "summary",
        "website",
        "avatar_url",
        "fedi_enabled",
        "fedi_discoverable",
        "approves_followers",
    }
)


def publish_profile_update(user, *, profile=None) -> int:
    """Send the account's current document to its followers. Returns deliveries.

    The whole document goes: an ``Update`` replaces the object.
    """
    from users.models import get_or_create_profile

    profile = profile if profile is not None else get_or_create_profile(user)
    actor = getattr(user, "fediactor", None)
    if actor is None or not profile.fedi_enabled:
        # Nothing this account does leaves the server while that switch is off, and saying the
        # profile changed is something it does.
        return 0
    if not actor.followers.filter(state=FediFollower.ACCEPTED).exists():
        # An Update pushes a profile, it does not record it: with nobody to deliver to it would
        # only leave a copy in the outbox on every profile save.
        return 0

    document = actor_document(user, profile=profile, actor=actor)
    # The activity carries the context. An embedded object repeating it states the same terms
    # twice, and the outer one is what a reader expands against.
    context = document.pop("@context")
    activity = save_activity(
        actor,
        "Update",
        {"@context": context, "actor": ap_actor(actor), "object": document},
        visibility="public",
    )
    delivered = enqueue_fanout(activity)
    log_evt(
        "profile.update.published",
        actor_id=actor.actor_id,
        ap_id=activity.ap_id,
        deliveries=delivered,
    )
    return delivered


def announce_standing(user) -> int:
    """Tell the account's followers it was suspended, or is back. Returns deliveries.

    The document is short and ``suspended`` while suspended.
    """
    if getattr(user, "fediactor", None) is None:
        return 0
    delivered = publish_profile_update(user)
    log_evt("profile.standing.announced", actor_id=user.fediactor.actor_id, deliveries=delivered)
    return delivered


# --- What a peer says about itself -------------------------------------------


def icon_url(document: dict) -> str:
    """Return the picture an actor document points at: an ``Image``, a bare address, or (some
    Pleroma builds) a list of sizes.
    """
    icon = document.get("icon")
    for entry in icon if isinstance(icon, list) else [icon]:
        address = peer_link(entry.get("url") if isinstance(entry, dict) else entry)
        if address:
            return address
    return ""


def names_the_actor(obj, actor_id: str) -> bool:
    """Return whether ``obj`` is the actor document of whoever sent it, or one server could
    rewrite another's profile.
    """
    if not isinstance(obj, dict) or not is_actor_type(obj.get("type")):
        return False
    return same_actor(obj.get("id"), actor_id)


def refresh_follower_records(actor_id: str, document: dict) -> int:
    """Point every follower row at what the actor document says.

    An omitted field is kept: a missing inbox is not a closed one.
    """
    values = {
        "display_name": display_name_in(document),
        "avatar_url": icon_url(document),
        "inbox": document.get("inbox") or "",
        "shared_inbox": (document.get("endpoints") or {}).get("sharedInbox", "")
        if isinstance(document.get("endpoints"), dict)
        else "",
    }
    values = {name: value for name, value in values.items() if value}
    if not values:
        return 0
    moved = 0
    for follower in FediFollower.objects.filter(remote_actor_id=actor_id):
        changed = [name for name, value in values.items() if getattr(follower, name) != value]
        if not changed:
            continue
        for name in changed:
            setattr(follower, name, values[name])
        follower.save(update_fields=[*changed, "updated_at"])
        moved += 1
    return moved


def absorb_actor_update(actor_id: str, document: dict) -> bool:
    """Take in a peer's profile as it stands. Says whether anything moved.

    Only an account already on file: a stranger's Update must not fill the database.
    """
    from fedi.services.remote_sync import actor_defaults

    moved = False
    known = FediRemoteActor.objects.filter(id=actor_id).first()
    if known is not None:
        fields = actor_defaults(actor_id, document, probe_software=False)
        # Assigned as sent, empty included: a peer who cleared their bio meant to clear it, and
        # this is what a page of theirs is drawn from.
        changed = [name for name, value in fields.items() if getattr(known, name) != value]
        if changed:
            for name in changed:
                setattr(known, name, fields[name])
            known.save(update_fields=[*changed, "updated_at"])
            moved = True

    if refresh_follower_records(actor_id, document):
        moved = True
    # The copy held for signature checks and delivery is stale whatever else happened, as is
    # the published key.
    forget_cached_actor(actor_id)
    remember_published_key(actor_id, document)
    log_evt("profile.update.absorbed", remote_actor=actor_id, moved=moved)
    return moved


def forget_the_person_behind(actor_id: str, *, their_notes=()) -> dict:
    """Take down what still names an account that nobody serves.

    Replies are tombstoned and emptied, not dropped: the same Delete arrives twice.
    """
    from fedi.services.spam import held_address

    spellings = actor_spellings(actor_id)
    swept = {
        "followers": FediFollower.objects.filter(remote_actor_id__in=spellings).delete()[0],
        "following": FediFollowing.objects.filter(remote_actor_id__in=spellings).delete()[0],
        "likes": FediLike.objects.filter(actor_id__in=spellings).delete()[0],
        "shares": FediShare.objects.filter(actor_id__in=spellings).delete()[0],
        "held": FediInboxActivity.objects.filter(
            held_sender=held_address(actor_id),
            status__in=[FediInboxActivity.HELD, FediInboxActivity.RECEIVED],
        )
        .exclude(held_sender="")
        .delete()[0],
    }
    notes = [note for note in their_notes if note]
    if notes:
        swept["likes_on_them"] = FediLike.objects.filter(parent_note_id__in=notes).delete()[0]
        swept["shares_on_them"] = FediShare.objects.filter(parent_note_id__in=notes).delete()[0]
    swept["replies"] = FediReply.objects.filter(
        author_actor_id__in=spellings, deleted_at__isnull=True
    ).update(
        deleted_at=timezone.now(),
        author_display_name="",
        author_username="",
        author_avatar_url="",
        author_profile_url="",
        content_html="",
        raw={},
        raw_last_update={},
    )
    forget_cached_actor(actor_id)
    forget_keys(actor_id)
    from notifications import services as notify

    notify.forget_actor(actor_id)
    return swept


def forget_remote_actor(actor_id: str) -> bool:
    """Drop what is held for an account whose own server says it is gone.

    A ``Delete`` naming the actor (ActivityPub §6.4); replies are tombstoned.
    """
    if not actor_id:
        return False
    removed, _ = FediRemoteActor.objects.filter(id__in=actor_spellings(actor_id)).delete()
    swept = forget_the_person_behind(actor_id)
    log_evt(
        "profile.deleted",
        remote_actor=actor_id,
        rows=removed,
        replies=swept["replies"],
    )
    return True
