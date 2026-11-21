"""Serve a Note under its own id, as a document that stands on its own.

A note delivered to a peer travels inside a Create, and inherits that activity's
context. Dereferenced under its own id it has no wrapper to inherit from, so the
context has to be part of it — Mastodon drops a body without one before parsing
it, which is enough to make a permalink unresolvable and a reply unthreadable.

It is the same context either way: see ``AP_CONTEXT`` in :mod:`fedi.utils`. The
two used to be written out separately, and a note served under its own id
declared four of the terms it was using while the activity carrying it declared
none.
"""

from __future__ import annotations

from uuid import uuid4

from django.conf import settings
from django.contrib.auth.base_user import AbstractBaseUser
from django.db import models, transaction
from django.urls import reverse
from django.utils import timezone

from fedi.audience import Visibility, addressed_as, narrower, standing_for
from fedi.models import FediActivity, FediActor, FediFollower, FediLike, FediReply, FediShare
from fedi.services.domains import is_suspended, published_as
from fedi.utils import (
    AP_CONTEXT,
    absolute_url,
    actor_spellings,
    ap_actor,
    enqueue_fanout,
    normalize_ap_id,
)
from fedi.utils_remote import is_local_iri


def note_document(note: dict) -> dict:
    """Return a stored Note ready to be served under its own id."""
    if not note or "@context" in note:
        return note
    # Kept first, where a reader looks for it.
    return {"@context": AP_CONTEXT, **note}


# Where this server would show what it has filed under a word. Published on
# every hashtag it emits, because a hashtag is a link: a reader's own server
# rewrites it to its local timeline for that word, and one that does not still
# has somewhere to send whoever clicks.
HASHTAG_PATH = "/tags/"


def hashtag_href(name: str) -> str:
    """Return the address a hashtag names, in the shape every server spells it."""
    return absolute_url(f"{HASHTAG_PATH}{name.lower()}")


def hashtag_tags(names) -> list[dict]:
    """Return the ``tag`` entries that make a note's words real hashtags.

    A run of ``#Movie`` in a sentence is text, and text is all it stays: what a
    server files a post under is what the post declares here (ActivityStreams
    2.0 §4.6, ``Hashtag`` as Mastodon spells it). Declared beside the catalogue
    entry the note already carries — a reader looking for the work takes the one
    it knows and steps over these.
    """
    return [{"type": "Hashtag", "name": f"#{name}", "href": hashtag_href(name)} for name in names]


def note_collections(note_uuid) -> dict:
    """Return what hangs off a note: its likes, its boosts, and its answers.

    The first two are ActivityPub §5.7 and §5.8. The third is what a server
    that comes across one of our notes follows to find the conversation under
    it — without it every post of ours reads, anywhere else, as one nobody has
    ever said anything about.

    One helper rather than three lines repeated at each place a note is built,
    because a collection added to two of them and not the third is a note that
    hides its own thread depending on what it is about.
    """
    return {
        name: {"id": absolute_url(reverse(route, args=[note_uuid])), "type": "Collection"}
        for name, route in (
            ("likes", "note_likes"),
            ("shares", "note_shares"),
            ("replies", "note_replies"),
        )
    }


def as_first_sight(payload: dict) -> dict:
    """Return an activity as it should read to a peer that has never seen it.

    An edit rewrites a note's activity in place, so the row that was a ``Create``
    becomes an ``Update`` and stays one. That is the right verb on the wire while
    it is being delivered to peers that already hold the note, and the wrong one
    everywhere it is offered to somebody who does not: Takahe answers an ``Update``
    naming a post it has never seen with ``by_ap(create=False)``, catches the
    ``DoesNotExist`` and moves on, so the note is dropped without a word. Mastodon
    does the same, and neither is being difficult — an update to nothing is not an
    edit.

    So the outbox, the catch-up a new follower is sent and a delivery to a follower
    no send has reached yet all say ``Create``, and ``Update`` is kept for the live
    delivery that has a copy to correct. The edit's
    ``updated`` goes too, from the note and from the activity: Mastodon marks a new
    status "Edited" whenever its ``updated`` differs from its ``published``, and a
    reader seeing a post for the first time has seen no edit. The pieces the note
    carries keep theirs, which is where a catalogue peer compares two entries.
    Anything that is not an edit of a note — a boost, a like, a farewell — is handed
    back untouched.
    """
    if not isinstance(payload, dict) or payload.get("type") != "Update":
        return payload
    obj = payload.get("object")
    if not isinstance(obj, dict) or obj.get("type") != "Note":
        return payload
    first_sight = {key: value for key, value in payload.items() if key != "updated"}
    first_sight["type"] = "Create"
    first_sight["object"] = {key: value for key, value in obj.items() if key != "updated"}
    return first_sight


def start_over_if_moved(user: AbstractBaseUser, row: models.Model) -> None:
    """Let ``row``'s note go when it has to be published anew rather than edited in place.

    A note keeps its audience for life: an ``Update`` that re-addresses it
    reaches nobody who did not already hold it, and leaves a copy with every
    server that did. So an entry whose visibility moved has its note withdrawn
    from whoever had it and a new one, at a new address, written for whoever
    may read it now. A note already taken down is written anew as well: its
    address now names a deletion. A note narrowed only by its author's limit
    (:func:`published_as`) has not moved, nor one published before it, nor one
    published under it once it is lifted (:func:`stands_in_place`).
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

    So it is while it stands addressed as the entry is, or as its author's limit
    narrows that now, or as a limit narrowed it when it was written, lifted
    since: the entry did not move, the limit did. A note the entry is then set
    to the audience of is one its author chose, and widening the entry again
    moves it.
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
    """Return the visibility ``row``'s note is addressed with, once :func:`start_over_if_moved` ran.

    The one it was published with while it stands, since an edit never
    re-addresses a note; for a new one, as far as its author may reach now.
    """
    if row.activity is not None:
        return row.activity.visibility
    return published_as(getattr(user, "fediactor", None), row.visibility)


def withdraw_note(user: AbstractBaseUser, act: FediActivity | None, note_id: str) -> None:
    """Rewrite the row a note was published in into its ``Delete``, and send it.

    Addressed as the note was, and sent to whoever it was sent to and whoever
    reacted to it (:func:`tell_who_reacted`): a withdrawal reaching wider than
    the post would tell the others it had existed. Read
    against ``fedi_enabled`` alone, and not against the switch the note went out
    under — those say what a member wants published, and a withdrawal is not a
    publication: gated on them, a note would stand on every server holding it.
    """
    if not note_id or not act:
        return
    profile = getattr(user, "userprofile", None)
    actor = getattr(user, "fediactor", None)
    publish = bool(settings.ACTIVITYPUB_ENABLED and profile and actor and profile.fedi_enabled)
    act.visibility = standing_for(act.visibility)
    act.type = "Delete"
    act.ap_id = absolute_url(reverse("activity", args=[uuid4()]))
    act.payload = {
        "@context": AP_CONTEXT,
        "id": act.ap_id,
        "type": "Delete",
        "actor": ap_actor(actor) if actor else "",
        "object": note_id,
        **addressed_as(act.visibility, actor.followers_url if actor else ""),
    }
    act.deleted_at = timezone.now()
    act.save(update_fields=["type", "ap_id", "payload", "deleted_at", "visibility", "updated_at"])
    # Whatever the note collected goes with it: a line offering a post that is
    # no longer served is a line offering a 404.
    from notifications import services as notify

    notify.forget_post(note_id)
    if publish:
        transaction.on_commit(lambda: enqueue_fanout(act))
        tell_who_reacted(act, note_id)


def note_at(user: AbstractBaseUser, note_id: str) -> FediActivity | None:
    """The activity ``user`` published the note ``note_id`` in.

    For a row that keeps only the address of its note, not the activity.
    """
    if not note_id:
        return None
    return FediActivity.objects.filter(
        actor=getattr(user, "fediactor", None), payload__object__id=note_id
    ).first()


def withdraw_note_at(user: AbstractBaseUser, note_id: str) -> None:
    """Withdraw the note ``user`` published at ``note_id``; see :func:`note_at`."""
    withdraw_note(user, note_at(user, note_id), note_id)


def tell_who_reacted(act: FediActivity, note_id: str) -> None:
    """Send the withdrawal ``act`` to every account elsewhere that liked, boosted or answered.

    The fanout reaches the followers, and a reaction reaches further: Takahe
    fetches and keeps the post a ``Like`` or an ``Announce`` names, so a server
    holds a copy because one of its accounts reacted, whether or not anybody
    there follows the author. Mastodon's own ``Delete`` goes to them too
    (``StatusReachFinder``). It tells them nothing they did not know: they saw
    the post. Left out: this server's accounts, which read the table the post
    was taken from; followers the fanout reaches; suspended servers.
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

    The note itself is untouched — withdrawn, or still standing and carrying
    what was true when it was said. The row simply stops claiming it, so the
    next note it publishes gets an identity of its own rather than rewriting
    somebody else's sentence. Past the model's default manager, which hides an
    entry taken back.
    """
    row.fedi_review_uuid = None
    row.ap_object_id = ""
    row.activity = None
    type(row)._base_manager.filter(pk=row.pk).update(
        fedi_review_uuid=None, ap_object_id="", activity=None
    )
