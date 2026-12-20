"""Serve a Note under its own id, as a document that stands on its own.

Mastodon drops a body without a context, so it is part of the note (``AP_CONTEXT``).
"""

from __future__ import annotations

from collections.abc import Iterable
from functools import partial

from django.contrib.auth.base_user import AbstractBaseUser
from django.db import models, transaction
from django.utils import timezone

from fedi.audience import Visibility, addressed_as, narrower, standing_for
from fedi.cards import LIST
from fedi.models import FediActivity, FediActor, FediFollower, FediLike, FediReply, FediShare
from fedi.services.blocks import kept_apart
from fedi.services.domains import is_suspended, published_as
from fedi.services.note_collections import served
from fedi.utils import (
    AP_CONTEXT,
    actor_spellings,
    ap_actor,
    fan_out_after_commit,
    may_deliver,
    new_activity_id,
    normalize_ap_id,
    once_after_commit,
)
from fedi.utils_remote import is_local_iri
from moviebuff.sensitive_titles import is_explicit


def note_document(note: dict) -> dict:
    """Return a stored Note ready to be served under its own id."""
    if not note:
        return note
    note = served([{"object": note}])[0]["object"]
    if "@context" in note:
        return note
    # Kept first, where a reader looks for it.
    return {"@context": AP_CONTEXT, **note}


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
    if stands_in_place(
        act, getattr(user, "fediactor", None), row.visibility, adult=is_explicit(row)
    ):
        return
    if act.deleted_at is None:
        withdraw_note(user, act, row.ap_object_id)
    forget_note(row)


def stands_in_place(
    act: FediActivity, actor: FediActor | None, visibility: str, *, adult: bool = False
) -> bool:
    """Whether the note ``act`` is edited in place for an entry now at ``visibility``.

    True also when only its author's limit narrowed it: the limit moved, not the entry.
    """
    if act.deleted_at is not None:
        return False
    # A note that left public before its title was flagged starts over, never stays public.
    if adult and act.visibility == Visibility.PUBLIC:
        return False
    reaching = {visibility, published_as(actor, visibility, adult=adult)}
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
    return published_as(getattr(user, "fediactor", None), row.visibility, adult=is_explicit(row))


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


def tell_the_named(actor, named, payload, *, followers_reached: bool) -> None:
    """Deliver ``payload``, once committed, to each account it names that the fanout did not reach.

    An account of ours needs none: the post is already in the table its pages draw from.
    """
    named = list(named)
    if named:
        reached = _followers(actor) if followers_reached else set()
        _send_once(actor, named, payload, reached=reached)


def _followers(actor) -> set[str]:
    """Every spelling of ``actor``'s accepted followers: the accounts a fanout reaches."""
    reached = set()
    for follower in actor.followers.filter(state=FediFollower.ACCEPTED).values_list(
        "remote_actor_id", flat=True
    ):
        reached |= actor_spellings(follower)
    return reached


def _send_once(actor, targets: Iterable[str], payload: dict, *, reached: set[str]) -> None:
    """Send ``payload`` once committed, once to each account elsewhere ``reached`` leaves out."""
    once = {}
    for target in targets:
        if (
            target
            and target not in reached
            and not is_local_iri(target)
            and not is_suspended(target)
        ):
            once.setdefault(target.rstrip("/"), target)
    if not once:
        return
    from ..tasks import _queue, send_to_actor

    actor_id = actor.id

    def tell():
        for target in once.values():
            _queue(send_to_actor, actor_id, target, payload)

    transaction.on_commit(tell)


def mentioned_by(note) -> list[str]:
    """The accounts a note of ours names in its ``Mention`` tags, in order."""
    from .mentions import mentioned_in

    return list(dict.fromkeys(mentioned_in(note if isinstance(note, dict) else {})))


def tell_the_mentioned(act: FediActivity, *, before: Iterable[str] = ()) -> None:
    """Send the post ``act`` carries to the accounts it names, and tell the members here.

    Those named before an edit hear of it too; one named anew also gets it as a ``Create``.
    """
    note = act.payload.get("object") if isinstance(act.payload, dict) else None
    named = mentioned_by(note)
    # One kept apart since the last version reads none of the edit.
    before = [address for address in before if not kept_apart(act.actor, address)]
    once_after_commit(
        ("mentioned", act.pk),
        partial(_tell_the_mentioned_as_committed, act.pk, before, new=act.type == "Create"),
    )

    from notifications import services as notify

    author = notify.local_brief(act.actor.user)
    for address in named:
        if is_local_iri(address):
            notify.mentioned(notify.user_behind(address), author, note)
    for address in before:
        if is_local_iri(address) and address not in named:
            notify.unmentioned(notify.user_behind(address), note.get("id") or "")


def _tell_the_mentioned_as_committed(activity_pk: int, before: list[str], *, new: bool) -> None:
    """Send the accounts it names the post as it stands at the commit, once a gesture."""
    act = FediActivity.objects.select_related("actor").filter(pk=activity_pk).first()
    # Taken down or kept to its author since: its withdrawal tells whoever must hear.
    if (
        act is None
        or act.type not in ("Create", "Update")
        or act.backfilled
        or act.visibility == Visibility.DIRECT
    ):
        return
    named = mentioned_by(act.payload.get("object"))
    first_sight = as_first_sight(act.payload, act.ap_id)
    if new:
        tell_the_named(act.actor, named, first_sight, followers_reached=True)
        return
    fresh = [address for address in named if address not in before]
    tell_the_named(act.actor, fresh, first_sight, followers_reached=True)
    tell_the_named(act.actor, [*named, *before], act.payload, followers_reached=True)


def withdraw_note(user: AbstractBaseUser, act: FediActivity | None, note_id: str) -> None:
    """Rewrite the row a note was published in into its ``Delete``, and send it.

    Addressed as the note was, plus whoever reacted: wider would reveal the post existed.
    """
    if not note_id or not act:
        return
    actor = getattr(user, "fediactor", None)
    publish = actor is not None and may_deliver(user)
    named = mentioned_by(act.payload.get("object") if isinstance(act.payload, dict) else None)
    act.visibility = standing_for(act.visibility)
    act.type = "Delete"
    # The row keeps the Create's id, which then answers that it is gone.
    act.payload = post_delete(
        actor, note_id, activity_id=f"{note_id}#delete", visibility=act.visibility, named=named
    )
    act.deleted_at = timezone.now()
    act.save(update_fields=["type", "payload", "deleted_at", "visibility", "updated_at"])
    # Whatever the note collected goes with it, or a line would offer a 404.
    from notifications import services as notify

    notify.forget_post(note_id)
    if publish:
        fan_out_after_commit(act)
        tell_who_reacted(act, note_id, named=named)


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
    standing = posts.order_by("-created_at").values_list("visibility", "payload").first()
    if standing is None:
        return "none"
    standing, held = standing
    named = mentioned_by(held.get("object") if isinstance(held, dict) else None)
    if posts.filter(action=LIST).exists():
        return "list"
    visibility = standing_for(standing)
    posts.update(deleted_at=timezone.now())
    from notifications import services as notify

    notify.forget_post(note_id)
    if not publish:
        return "taken"
    payload = post_delete(
        actor, note_id, activity_id=new_activity_id(), visibility=visibility, named=named
    )
    withdrawal = FediActivity.objects.create(
        actor=actor, ap_id=payload["id"], type="Delete", payload=payload, visibility=visibility
    )
    fan_out_after_commit(withdrawal)
    tell_who_reacted(withdrawal, note_id, named=named)
    return "taken"


def tell_who_reacted(
    act: FediActivity, note_id: str, *, named: Iterable[str] = (), told: Iterable[str] = ()
) -> None:
    """Send the withdrawal ``act`` to the accounts it ``named`` and to every account elsewhere that
    liked, boosted or answered, once each; those already ``told`` are left out.

    Takahe keeps a copy because one of its accounts reacted, followed or not.
    """
    note = normalize_ap_id(note_id or "")
    reactors = (
        {
            *FediLike.objects.filter(parent_note_id=note).values_list("actor_id", flat=True),
            *FediShare.objects.filter(parent_note_id=note).values_list("actor_id", flat=True),
            # An answer's own answers sit in the thread it belongs to.
            *FediReply.objects.filter(
                models.Q(parent_note_id=note) | models.Q(parent_reply__ap_id=note)
            ).values_list("author_actor_id", flat=True),
        }
        if note
        else set()
    )
    targets = [*named, *sorted(reactors)]
    if not targets:
        return
    # A post for the accounts it names is fanned out to no follower at all.
    reached = _followers(act.actor) if act.visibility != Visibility.DIRECT else set()
    for address in told:
        reached |= actor_spellings(address)
    _send_once(act.actor, targets, act.payload, reached=reached)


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
