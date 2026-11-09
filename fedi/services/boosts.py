"""A post one of the accounts we follow passed on, written by somebody else.

An ``Announce`` naming a note of ours is a reaction to that note and belongs with
the other reactions — see :mod:`fedi.services.peer_reactions`. This module is the other
case: a peer boosting something published somewhere else entirely. Nothing of
it is on this server, so the note is fetched from the address the boost names
and stored under the account that wrote it, not under the one that passed it
on. A page of somebody's films has to hold what they watched.

Only a note this server can read as an entry about a title is kept. A boost carries
whatever its author felt like boosting, and a movie log is not a place to store
strangers' posts about anything at all.
"""

from __future__ import annotations

from urllib.parse import urlparse

from fedi.models import FediBoost, FediFollowing, FediRemoteActivity, FediRemoteActor
from fedi.services.domains import is_suspended
from fedi.services.movies import MOVIE_TYPE
from fedi.services.remote_sync import record_remote_activity, remote_actor_for
from fedi.services.tv import is_tv_note
from fedi.utils import actor_spellings, fetch_ap_object, normalize_ap_id, same_actor
from fedi.utils_remote import is_local_iri
from moviebuff.logs import log_evt


def about_a_title(obj) -> bool:
    """Whether a note is about something this server keeps a catalogue of."""
    if not isinstance(obj, dict) or obj.get("type") != "Note":
        return False
    if isinstance(obj.get("movie"), dict):
        return True
    tags = obj.get("tag")
    if isinstance(tags, list) and any(
        isinstance(tag, dict) and tag.get("type") == MOVIE_TYPE for tag in tags
    ):
        return True
    return is_tv_note(obj)


def _named_id(value) -> str:
    """Return the IRI a field names, written bare or as an object."""
    if isinstance(value, dict):
        value = value.get("id")
    if isinstance(value, list):
        value = next((item for item in value if isinstance(item, str)), None)
    return normalize_ap_id(value) if isinstance(value, str) else ""


def _followed(actor_id: str) -> bool:
    """Whether anybody here follows this account, however the follow spells it."""
    return FediFollowing.objects.filter(
        remote_actor_id__in=actor_spellings(actor_id), state=FediFollowing.ACCEPTED
    ).exists()


def _author_of(note: dict) -> str:
    """Return who wrote ``note``, spelled as written unless only the other spelling is held.

    The spelling their own server writes is the one its ``Update`` and its
    ``Delete`` name, and the one their profile here is read under; another
    spelling is taken only so as not to hold the same account twice.
    """
    value = note.get("attributedTo")
    if isinstance(value, dict):
        value = value.get("id")
    if isinstance(value, list):
        value = next((item for item in value if isinstance(item, str)), None)
    if not isinstance(value, str) or not value:
        return ""
    held = set(
        FediRemoteActor.objects.filter(id__in=actor_spellings(value)).values_list("id", flat=True)
    )
    return value if value in held or not held else min(held)


def ingest_boost(activity: dict, booster_actor_id: str) -> FediBoost | None:
    """Store a boost of somebody else's post. Returns ``None`` when it is not kept.

    The note is read from its own address rather than from anything the boost
    carried: an ``Announce`` is not a licence to publish under the name of the
    account it names, and an embedded copy is whatever the booster's server
    chose to write.
    """
    ap_id = normalize_ap_id(activity.get("id") or "")
    note_id = _named_id(activity.get("object"))
    if not ap_id or not note_id or not booster_actor_id:
        return None
    if is_local_iri(note_id):
        # One of ours: the boost is a reaction to it and is already counted there.
        return None
    if is_suspended(booster_actor_id):
        return None
    if not _followed(booster_actor_id):
        # A stranger's reading list is not a feed anybody here asked for.
        return None

    standing = FediBoost.objects.filter(ap_id=ap_id).first()
    if standing is not None:
        return standing

    note = fetch_ap_object(note_id)
    if not isinstance(note, dict) or normalize_ap_id(note.get("id") or "") != note_id:
        log_evt("boost.note.unreadable", remote_actor=booster_actor_id, object_id=note_id)
        return None
    if not about_a_title(note):
        log_evt("boost.note.off_topic", remote_actor=booster_actor_id, object_id=note_id)
        return None

    author_id = _author_of(note)
    if not author_id or urlparse(author_id).hostname != urlparse(note_id).hostname:
        log_evt("boost.author.mismatch", remote_actor=booster_actor_id, object_id=note_id)
        return None
    if is_suspended(author_id):
        log_evt("boost.author.suspended", remote_actor=booster_actor_id, object_id=note_id)
        return None
    if same_actor(author_id, booster_actor_id) or _followed(author_id):
        # Their own posts already arrive, and arrive attributed to them. A
        # second copy of one under a boost is the same post twice in a feed.
        return None

    booster = remote_actor_for(booster_actor_id)
    if booster is None:
        return None
    record_remote_activity(
        author_id,
        {"id": note_id, "type": "Create", "actor": author_id, "object": note},
    )
    stored = FediRemoteActivity.objects.filter(ap_id=note_id).first()
    if stored is None:
        return None

    boost, _ = FediBoost.objects.update_or_create(
        ap_id=ap_id, defaults={"booster": booster, "activity": stored}
    )
    log_evt(
        "boost.stored",
        remote_actor=booster_actor_id,
        author_url=author_id,
        object_id=note_id,
    )
    return boost


def forget_boost(undone, booster_actor_id: str) -> bool:
    """Drop a boost its author took back (ActivityPub §7.12).

    Only the account that passed the post on can take it back, and the post
    itself stays: it was never theirs to withdraw.
    """
    ap_id = _named_id(undone)
    if not ap_id or not booster_actor_id:
        return False
    removed, _ = FediBoost.objects.filter(ap_id=ap_id, booster_id=booster_actor_id).delete()
    return bool(removed)
