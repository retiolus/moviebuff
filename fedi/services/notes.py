"""Serve a Note under its own id, as a document that stands on its own.

Mastodon drops a body without a context, so it is part of the note (``AP_CONTEXT``).
"""

from __future__ import annotations

from collections.abc import Iterable

from django.contrib.auth.base_user import AbstractBaseUser
from django.db import models, transaction
from django.utils import timezone

from fedi.audience import Visibility, addressed_as, narrower, standing_for
from fedi.cards import LIST
from fedi.models import FediActivity, FediActor, FediFollower, FediLike, FediReply, FediShare
from fedi.services.domains import is_suspended, published_as
from fedi.services.note_collections import served
from fedi.utils import (
    AP_CONTEXT,
    absolute_url,
    actor_spellings,
    ap_actor,
    fan_out_after_commit,
    may_deliver,
    new_activity_id,
    normalize_ap_id,
)
from fedi.utils_remote import is_local_iri


def note_document(note: dict) -> dict:
    """Return a stored Note ready to be served under its own id."""
    if not note:
        return note
    note = served([{"object": note}])[0]["object"]
    if "@context" in note:
        return note
    # Kept first, where a reader looks for it.
    return {"@context": AP_CONTEXT, **note}


# Where this server shows what it filed under a word; a reader's server rewrites the hashtag
# link to its local timeline, and one that does not still has somewhere to send the click.
HASHTAG_PATH = "/tags/"


def hashtag_href(name: str) -> str:
    """Return the address a hashtag names, in the shape every server spells it."""
    return absolute_url(f"{HASHTAG_PATH}{name.lower()}")


def hashtag_tags(names) -> list[dict]:
    """Return the ``tag`` entries that make a note's words real hashtags.

    A ``#Movie`` in a sentence is only text; servers file by what the post declares.
    """
    return [{"type": "Hashtag", "name": f"#{name}", "href": hashtag_href(name)} for name in names]


def as_first_sight(payload: dict, created_as: str = "") -> dict:
    """Return an activity as it should read to a peer that has never seen it.

    Takahe and Mastodon drop an ``Update`` of an unseen post: it says ``Create``, under
    ``created_as``, the id its row keeps, when given.
    """
    if not isinstance(payload, dict) or payload.get("type") != "Update":
        return payload
    obj = payload.get("object")
    if not isinstance(obj, dict) or obj.get("type") != "Note":
        return payload
    # Mastodon marks a status "Edited" whenever ``updated`` differs from ``published``.
    first_sight = {key: value for key, value in payload.items() if key != "updated"}
    first_sight["type"] = "Create"
    if created_as:
        first_sight["id"] = created_as
    first_sight["object"] = {key: value for key, value in obj.items() if key != "updated"}
    return first_sight


def start_over_if_moved(user: AbstractBaseUser, row: models.Model) -> None:
    """Let ``row``'s note go when it has to be published anew rather than edited in place.

    A note keeps its audience for life: an ``Update`` reaches nobody new.
    """
    act = row.activity
    if act is None:
        return
    if stands_in_place(act, getattr(user, "fediactor", None), row.visibility):
        return
    if act.deleted_at is None:
        withdraw_note(user, act, row.ap_object_id)
    forget_note(row)


def stands_in_place(act: FediActivity, actor: FediActor | None, visibility: str) -> bool:
    """Whether the note ``act`` is edited in place for an entry now at ``visibility``.

    True also when only its author's limit narrowed it: the limit moved, not the entry.
    """
    if act.deleted_at is not None:
        return False
    reaching = {visibility, published_as(actor, visibility)}
    if act.narrowed_by_limit:
        reaching.add(narrower(visibility, Visibility.UNLISTED))
    if act.visibility not in reaching:
        return False
    if act.narrowed_by_limit and act.visibility == visibility:
        act.narrowed_by_limit = False
        FediActivity.objects.filter(pk=act.pk).update(narrowed_by_limit=False)
    return True


def note_visibility(user: AbstractBaseUser, row: models.Model) -> str:
    """Return the visibility ``row``'s note is addressed with.

    An edit never re-addresses a standing note; call after :func:`start_over_if_moved`.
    """
    if row.activity is not None:
        return row.activity.visibility
    return published_as(getattr(user, "fediactor", None), row.visibility)


def tombstone(note_id: str) -> dict:
    """Return what a post's ``Delete`` names: BookWyrm reads a bare id as an account."""
    return {"id": note_id, "type": "Tombstone"}


def post_delete(
    actor: FediActor | None,
    note_id: str,
    *,
    activity_id: str,
    visibility: str,
    named: Iterable[str] = (),
) -> dict:
    """Return the ``Delete`` of the post at ``note_id``, addressed as it stood and to ``named``."""
    return {
        "@context": AP_CONTEXT,
        "id": activity_id,
        "type": "Delete",
        "actor": ap_actor(actor) if actor else "",
        "object": tombstone(note_id),
        **addressed_as(visibility, actor.followers_url if actor else "", named),
    }


def withdraw_note(user: AbstractBaseUser, act: FediActivity | None, note_id: str) -> None:
    """Rewrite the row a note was published in into its ``Delete``, and send it.

    Addressed as the note was, plus whoever reacted: wider would reveal the post existed.
    """
    if not note_id or not act:
        return
    actor = getattr(user, "fediactor", None)
    publish = actor is not None and may_deliver(user)
    act.visibility = standing_for(act.visibility)
    act.type = "Delete"
    # The row keeps the Create's id, which then answers that it is gone.
    act.payload = post_delete(
        actor, note_id, activity_id=f"{note_id}#delete", visibility=act.visibility
    )
    act.deleted_at = timezone.now()
    act.save(update_fields=["type", "payload", "deleted_at", "visibility", "updated_at"])
    # Whatever the note collected goes with it, or a line would offer a 404.
    from notifications import services as notify

    notify.forget_post(note_id)
    if publish:
        fan_out_after_commit(act)
        tell_who_reacted(act, note_id)


def note_at(user: AbstractBaseUser, note_id: str) -> FediActivity | None:
    """The activity ``user`` published the note ``note_id`` in, for a row keeping only the
    address.
    """
    if not note_id:
        return None
    return FediActivity.objects.filter(
        actor=getattr(user, "fediactor", None),
        type__in=("Create", "Update"),
        payload__object__id=note_id,
    ).first()


def withdraw_note_at(user: AbstractBaseUser, note_id: str) -> None:
    """Withdraw the note ``user`` published at ``note_id``; see :func:`note_at`."""
    withdraw_note(user, note_at(user, note_id), note_id)


@transaction.atomic
def take_down_post(actor: FediActor, note_id: str, *, publish: bool) -> str:
    """Take down ``actor``'s post at ``note_id`` and, when ``publish``, send its ``Delete``."""
    posts = actor.activities.filter(
        payload__object__id=note_id, type__in=("Create", "Update"), deleted_at__isnull=True
    )
    standing = posts.order_by("-created_at").values_list("visibility", flat=True).first()
    if standing is None:
        return "none"
    if posts.filter(action=LIST).exists():
        return "list"
    visibility = standing_for(standing)
    posts.update(deleted_at=timezone.now())
    from notifications import services as notify

    notify.forget_post(note_id)
    if not publish:
        return "taken"
    payload = post_delete(actor, note_id, activity_id=new_activity_id(), visibility=visibility)
    withdrawal = FediActivity.objects.create(
        actor=actor, ap_id=payload["id"], type="Delete", payload=payload, visibility=visibility
    )
    fan_out_after_commit(withdrawal)
    tell_who_reacted(withdrawal, note_id)
    return "taken"


def tell_who_reacted(act: FediActivity, note_id: str) -> None:
    """Send the withdrawal ``act`` to every account elsewhere that liked, boosted or answered.

    Takahe keeps a copy because one of its accounts reacted, followed or not.
    """
    note = normalize_ap_id(note_id or "")
    if not note:
        return
    reactors = {
        *FediLike.objects.filter(parent_note_id=note).values_list("actor_id", flat=True),
        *FediShare.objects.filter(parent_note_id=note).values_list("actor_id", flat=True),
        *FediReply.objects.filter(parent_note_id=note).values_list("author_actor_id", flat=True),
    }
    reached = set()
    # A post for the accounts it names is fanned out to no follower at all.
    if act.visibility != Visibility.DIRECT:
        for follower in act.actor.followers.filter(state=FediFollower.ACCEPTED).values_list(
            "remote_actor_id", flat=True
        ):
            reached |= actor_spellings(follower)
    targets = {}
    for reactor in sorted(reactors):
        if not reactor or reactor in reached or is_local_iri(reactor) or is_suspended(reactor):
            continue
        targets.setdefault(reactor.rstrip("/"), reactor)
    if not targets:
        return
    from fedi.tasks import _queue, send_to_actor

    actor_id, payload = act.actor_id, act.payload

    def tell():
        for target in targets.values():
            _queue(send_to_actor, actor_id, target, payload)

    transaction.on_commit(tell)


def forget_note(row: models.Model) -> None:
    """Let go of the note an entry published, so the next thing it says is new.

    Goes past the default manager, which hides an entry taken back.
    """
    row.fedi_review_uuid = None
    row.ap_object_id = ""
    row.activity = None
    type(row)._base_manager.filter(pk=row.pk).update(
        fedi_review_uuid=None, ap_object_id="", activity=None
    )
