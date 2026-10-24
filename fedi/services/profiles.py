"""A profile changed — ours to announce, or a peer's to take in.

ActivityPub §6.3 says an ``Update`` carries the object as it now stands and
replaces what its receiver held. A profile is such an object: every server that
has heard of an account keeps its name, its words and its picture, and both
halves of keeping those in step live here.
"""

from __future__ import annotations

from django.utils import timezone

from fedi.actors.document import actor_document
from fedi.keys import forget_keys, remember_published_key
from fedi.models import (
    FediBlock,
    FediFollower,
    FediFollowing,
    FediLike,
    FediRemoteActor,
    FediReply,
    FediShare,
)
from fedi.utils import (
    ap_actor,
    enqueue_fanout,
    forget_cached_actor,
    same_actor,
    save_activity,
)
from moviebuff.logs import log_evt

# What an account can call itself. Anything outside this is an object that
# happens to have arrived in an Update, and belongs to the branch that reads
# posts (ActivityStreams 2.0 Vocabulary §2, Actor Types).
ACTOR_TYPES = frozenset({"Person", "Service", "Group", "Organization", "Application"})

# The parts of a profile another server keeps its own copy of. Changing one of
# them is what an Update is for; changing anything else — a language, whether
# specials count towards a show — never left this server, and announcing it
# would be telling followers about something they cannot see.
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

    The whole document goes, not the part that moved: an ``Update`` replaces
    the object it names, and a peer sent half a profile would show half a
    profile.
    """
    from users.models import get_or_create_profile

    profile = profile if profile is not None else get_or_create_profile(user)
    actor = getattr(user, "fediactor", None)
    if actor is None or not profile.fedi_enabled:
        # Nothing this account does leaves the server while that switch is off,
        # and saying the profile changed is something it does.
        return 0
    if not actor.followers.filter(state=FediFollower.ACCEPTED).exists():
        # An Update is how a profile is pushed, not how it is recorded. The
        # document it carries is what the actor address already answers with,
        # so one written with nobody to deliver it to tells no reader anything
        # they could not have fetched, and every profile saved on a quiet
        # account would leave a copy of itself in the outbox.
        return 0

    document = actor_document(user, profile=profile, actor=actor)
    # The activity carries the context. An embedded object repeating it states
    # the same terms twice, and the outer one is what a reader expands against.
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


# --- What a peer says about itself -------------------------------------------


def icon_url(document: dict) -> str:
    """Return the picture an actor document points at.

    Servers disagree about the shape: an ``Image`` object is the common one, a
    bare address happens, and a list of sizes comes off some Pleroma builds. A
    reader that only knows the first shows no picture for the other two.
    """
    icon = document.get("icon")
    if isinstance(icon, dict):
        return icon.get("url") or ""
    if isinstance(icon, str):
        return icon
    if isinstance(icon, list):
        for entry in icon:
            if isinstance(entry, dict) and entry.get("url"):
                return entry["url"]
            if isinstance(entry, str) and entry:
                return entry
    return ""


def names_the_actor(obj, actor_id: str) -> bool:
    """Return whether ``obj`` is the actor document of whoever sent it.

    The sender has already been checked against the signature, so insisting the
    document names them is what stops one server rewriting another's profile.
    """
    if not isinstance(obj, dict) or obj.get("type") not in ACTOR_TYPES:
        return False
    return same_actor(obj.get("id"), actor_id)


def refresh_follower_records(actor_id: str, document: dict) -> int:
    """Point every follower row at what the actor document now says.

    A follower row keeps its own copy of the name, the picture and the inbox,
    because delivering to it must not wait on a profile being fetched first.
    A field the document does not carry leaves the stored one alone: a peer
    that sent no inbox has not closed it, and clearing it would strand every
    delivery.
    """
    values = {
        "display_name": document.get("name") or document.get("preferredUsername") or "",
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
    """Take in a peer's profile as it now stands. Says whether anything moved.

    Only an account already on file is written: an Update from a stranger is
    the same open invitation to fill the database with people nobody here
    follows that the branch reading posts already refuses.
    """
    from fedi.services.remote_sync import actor_defaults

    moved = False
    known = FediRemoteActor.objects.filter(id=actor_id).first()
    if known is not None:
        fields = actor_defaults(actor_id, document, probe_software=False)
        # Assigned as sent, empty included: a peer who cleared their bio meant
        # to clear it, and this is what a page of theirs is drawn from.
        changed = [name for name, value in fields.items() if getattr(known, name) != value]
        if changed:
            for name in changed:
                setattr(known, name, fields[name])
            known.save(update_fields=[*changed, "updated_at"])
            moved = True

    if refresh_follower_records(actor_id, document):
        moved = True
    # Whatever else happened, the copy held for signature checks and delivery is
    # now the old one — and the key it publishes is the one they now sign with.
    forget_cached_actor(actor_id)
    remember_published_key(actor_id, document)
    log_evt("profile.update.absorbed", remote_actor=actor_id, moved=moved)
    return moved


def forget_the_person_behind(actor_id: str, *, their_notes=()) -> dict:
    """Take down what still names an account that nobody serves any more.

    Written once for the two ways an account goes: a peer's server saying it is
    gone, and a member erased here. Both leave the same debris, because it is
    debris of the same shape — rows that name a person by address rather than
    hold them by relation, which is exactly what no cascade reaches.

    A reply is tombstoned rather than dropped, the way a single withdrawn reply
    is: the same Delete arrives twice often enough. But tombstoned and emptied —
    the name, the handle, the picture and the words were copied onto the row
    when it arrived, and a row that is invisible while still holding all four is
    not an erasure, it is a hidden copy.

    ``their_notes`` is for the account erased here: the reactions a peer left on its
    posts are filed under the note they are about, so they can only be found
    while the notes are still there to name. A peer's account has no notes here
    to be reacted to.
    """
    swept = {
        "followers": FediFollower.objects.filter(remote_actor_id=actor_id).delete()[0],
        "following": FediFollowing.objects.filter(remote_actor_id=actor_id).delete()[0],
        "likes": FediLike.objects.filter(actor_id=actor_id).delete()[0],
        "shares": FediShare.objects.filter(actor_id=actor_id).delete()[0],
    }
    notes = [note for note in their_notes if note]
    if notes:
        swept["likes_on_them"] = FediLike.objects.filter(parent_note_id__in=notes).delete()[0]
        swept["shares_on_them"] = FediShare.objects.filter(parent_note_id__in=notes).delete()[0]
    swept["replies"] = FediReply.objects.filter(
        author_actor_id=actor_id, deleted_at__isnull=True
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

    A deletion arrives as a ``Delete`` naming the actor rather than a post
    (ActivityPub §6.4). What it names is the person, so what goes is the row
    for them — and by cascade every entry and review filed under it — along with
    the follow in either direction and the reactions they left on our posts. Their
    replies are tombstoned rather than dropped, the way a single withdrawn
    reply is: the same Delete arrives twice often enough.
    """
    if not actor_id:
        return False
    removed, _ = FediRemoteActor.objects.filter(id=actor_id).delete()
    swept = forget_the_person_behind(actor_id)
    log_evt(
        "profile.deleted",
        remote_actor=actor_id,
        rows=removed,
        replies=swept["replies"],
    )
    return True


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
