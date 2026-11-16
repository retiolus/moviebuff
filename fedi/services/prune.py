"""Letting go of peers' posts nothing here holds on to any more.

A peer's post is kept because somebody here follows whoever wrote it — that is
the rule the inbox applies (see :mod:`fedi.tasks`). But a post outlives the
reason it came in. The follow is undone, or the post was never followed at all:
it was fetched to say what a followed account was answering, it was read off
the outbox of a profile somebody opened once, it was passed on by an account
since unfollowed. Nothing takes such a post down, and nobody reads it again.

Mastodon's answer is ``tootctl statuses remove``: a remote post nobody here has
touched, past a certain age, goes. This is the same answer. A post stays while
any of these holds:

- somebody here follows its author, or has asked to;
- a member liked it or passed it on;
- a member answered it;
- it is addressed to a member, as a mention of them is — Mastodon keeps those too;
- an account somebody here follows passed it on;
- a post that stays answers it, however far up — it is what that one is about;
- it came in less than ``days`` ago.

What goes takes with it what hangs from it and from nothing else: the review a
title's page drew from it, the list it carried, and the lines of its thread.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import timedelta

from django.db import transaction
from django.utils import timezone

from fedi.models import (
    FediActivity,
    FediActor,
    FediBoost,
    FediFollowing,
    FediReaction,
    FediRemoteActivity,
    FediRemoteList,
    FediRemoteReview,
    FediReply,
)
from fedi.utils import normalize_ap_id

# How long a post nobody holds on to is kept anyway. Mastodon's default, and
# long enough that a post fetched for a page somebody is reading is not taken
# from under them.
PRUNE_AFTER_DAYS = 90


@dataclass
class _Note:
    # Every account a post under this address came from. An address is the
    # author's to mint, but rows from two accounts can still name one, and the
    # one followed here is the one that keeps it.
    authors: set[str] = field(default_factory=set)
    answers: str = ""
    newest: object = None
    spellings: set[str] = field(default_factory=set)


def orphans(*, days: int = PRUNE_AFTER_DAYS, now=None) -> dict[str, _Note]:
    """Return, by note address, the peers' posts nothing here holds on to."""
    cutoff = (now or timezone.now()) - timedelta(days=days)
    notes: dict[str, _Note] = {}
    members = set(FediActor.objects.values_list("actor_id", flat=True))
    spoken_to = set()
    for object_id, author, answers, created_at, payload, addressees in (
        FediRemoteActivity.objects.exclude(object_id="")
        .values_list(
            "object_id", "remote_actor_id", "answers", "created_at", "payload", "addressees"
        )
        .iterator()
    ):
        if members.intersection(addressees.split()):
            spoken_to.add(object_id)
        note = notes.setdefault(object_id, _Note())
        note.authors.add(author)
        note.answers = note.answers or answers
        note.newest = created_at if note.newest is None else max(note.newest, created_at)
        # As the peer minted it: the review tables are keyed that way.
        obj = (payload or {}).get("object")
        if isinstance(obj, dict) and isinstance(obj.get("id"), str):
            note.spellings.add(obj["id"])

    followed = set(FediFollowing.objects.values_list("remote_actor_id", flat=True))
    kept = {
        object_id
        for object_id, note in notes.items()
        if note.authors & followed or note.newest >= cutoff
    }
    kept |= spoken_to
    kept |= set(FediReaction.objects.values_list("object_id", flat=True))
    kept |= set(
        FediActivity.objects.filter(deleted_at__isnull=True)
        .exclude(answers="")
        .values_list("answers", flat=True)
    )
    kept |= set(
        FediBoost.objects.filter(booster_id__in=followed).values_list(
            "activity__object_id", flat=True
        )
    )

    # An answer to a line in a thread is an answer to the conversation, and the
    # conversation is the post the thread hangs from.
    lines = dict(
        FediReply.objects.filter(deleted_at__isnull=True).values_list("ap_id", "parent_note_id")
    )
    kept |= {lines[address] for address in kept if address in lines}

    # Up every thread a kept post is part of: what it answers is what it is
    # about, and a card naming a post this server has just thrown away says
    # less than it did.
    frontier = kept & notes.keys()
    while frontier:
        above = {notes[object_id].answers for object_id in frontier}
        above |= {lines[address] for address in above if address in lines}
        frontier = (above & notes.keys()) - kept
        kept |= frontier

    return {object_id: note for object_id, note in notes.items() if object_id not in kept}


def prune(found: dict[str, _Note]) -> dict[str, int]:
    """Delete those posts and what hangs from them alone. Returns what went, by kind."""
    from tv.models import FediRemoteTvReview

    gone = {"posts": 0, "rows": 0, "reviews": 0, "lists": 0, "thread_lines": 0}
    addresses = list(found)
    for start in range(0, len(addresses), 500):
        batch = addresses[start : start + 500]
        spellings = set(batch).union(*(found[address].spellings for address in batch))
        authors = set().union(*(found[address].authors for address in batch))
        with transaction.atomic():
            gone["rows"] += (
                FediRemoteActivity.objects.filter(object_id__in=batch, remote_actor_id__in=authors)
                .delete()[1]
                .get("fedi.FediRemoteActivity", 0)
            )
            gone["reviews"] += FediRemoteReview.objects.filter(
                ap_id__in=spellings, remote_actor_id__in=authors
            ).delete()[0]
            gone["reviews"] += FediRemoteTvReview.objects.filter(
                ap_id__in=spellings, remote_actor_id__in=authors
            ).delete()[0]
            gone["lists"] += (
                FediRemoteList.objects.filter(note_id__in=batch, remote_actor_id__in=authors)
                .delete()[1]
                .get("fedi.FediRemoteList", 0)
            )
            gone["thread_lines"] += (
                FediReply.objects.filter(
                    parent_note_id__in={normalize_ap_id(address) for address in batch}
                )
                .delete()[1]
                .get("fedi.FediReply", 0)
            )
        gone["posts"] += len(batch)
    return gone
