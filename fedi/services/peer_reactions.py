"""What a peer puts on one of our notes: a ``Like``, or the ``Announce`` that boosts it.

ActivityPub §5.7 and §5.8 give a note a ``likes`` and a ``shares`` collection,
and this is what fills them. A reaction is kept only when it names a note this
server actually serves — otherwise anyone could fill the table with reactions on
objects nobody here has ever published — and was not left by an account kept
apart from the note's author.
"""

from fedi.models import FediLike, FediShare
from fedi.services.blocks import kept_apart
from fedi.services.domains import is_suspended
from fedi.services.farewell import remember_reactor
from fedi.services.replies import local_note_activity
from fedi.utils import normalize_ap_id

PEER_REACTIONS = {"Like": FediLike, "Announce": FediShare}


def _reacted_note(activity: dict) -> str:
    """Return the note an activity reacts to, whether written bare or as an object."""
    obj = activity.get("object")
    note_id = obj.get("id") if isinstance(obj, dict) else obj
    return note_id if isinstance(note_id, str) else ""


def record_reaction(activity: dict, actor_id: str, *, reactor: dict | None = None) -> bool:
    """Store a Like or an Announce a peer put on a local note.

    Keyed on the activity id, so the same delivery twice leaves one row.
    ``reactor`` is the actor document the signature was checked against, whose
    server is then owed the author's farewell. Returns whether anything was kept.
    """
    model = PEER_REACTIONS.get(activity.get("type", ""))
    ap_id = activity.get("id")
    note_id = _reacted_note(activity)
    if not model or not ap_id or not actor_id or is_suspended(actor_id):
        return False
    held = local_note_activity(note_id)
    if held is None or kept_apart(held.actor, actor_id):
        return False
    model.objects.update_or_create(
        ap_id=ap_id,
        defaults={
            "parent_note_id": normalize_ap_id(note_id),
            "actor_id": actor_id,
            "raw": activity,
        },
    )
    if reactor:
        remember_reactor(held.actor, reactor)
    return True


def forget_reaction(undone, actor_id: str) -> bool:
    """Drop the Like or Announce an Undo takes back (ActivityPub §7.12).

    The object may be the whole activity or only its id, so a bare id is looked
    for under both kinds. Only the peer that left one can take it back.
    """
    if isinstance(undone, dict):
        ap_id = undone.get("id")
        model = PEER_REACTIONS.get(undone.get("type", ""))
        models = [model] if model else []
    else:
        ap_id = undone if isinstance(undone, str) else None
        models = list(PEER_REACTIONS.values())
    if not ap_id or not actor_id:
        return False
    removed = 0
    for model in models:
        count, _ = model.objects.filter(ap_id=ap_id, actor_id=actor_id).delete()
        removed += count
    return bool(removed)
