"""What hangs off a note of ours: its likes, boosts and answers (ActivityPub §5.7, §5.8), as the
note names them and as they are served at their own addresses.
"""

from __future__ import annotations

from collections import Counter
from collections.abc import Iterable
from urllib.parse import urlparse

from django.db.models import Count
from django.urls import Resolver404, resolve, reverse

from fedi.audience import PUBLIC_AUDIENCE, audience_of
from fedi.models import FediLike, FediReaction, FediReply, FediShare
from fedi.utils import absolute_url
from fedi.utils_remote import is_local_iri


def note_collections(note_uuid, addressing: dict, *, new: bool = False) -> dict:
    """Return the collections a note names, ``addressing`` holding its ``to`` and ``cc``.

    A new note has nothing to count yet.
    """
    note_id = absolute_url(reverse("note_object", args=[note_uuid]))
    likes, shares = (0, 0) if new else reaction_counts([note_id])[note_id]
    return _collections(note_uuid, likes, shares, open_to_all=_open_to_all(addressing))


def served(payloads: list[dict]) -> list[dict]:
    """Return stored activities with each note of ours naming its collections as they stand."""
    ours = {}
    for payload in payloads:
        note = _note_in(payload)
        note_uuid = local_note_uuid(note.get("id")) if note else None
        if note_uuid is not None:
            ours[note["id"]] = (note_uuid, _open_to_all(note))
    if not ours:
        return payloads
    counts = reaction_counts(ours)
    fresh = {
        note_id: _collections(note_uuid, *counts[note_id], open_to_all=open_to_all)
        for note_id, (note_uuid, open_to_all) in ours.items()
    }
    return [
        {**payload, "object": {**note, **fresh[note["id"]]}}
        if (note := _note_in(payload)) and note.get("id") in fresh
        else payload
        for payload in payloads
    ]


def _note_in(payload) -> dict | None:
    note = payload.get("object") if isinstance(payload, dict) else None
    return note if isinstance(note, dict) and note.get("type") == "Note" else None


def local_note_uuid(note_id) -> str | None:
    """Return the uuid a note of ours is served under, or nothing.

    Read through the router; another MovieBuff's notes have the same path.
    """
    if not isinstance(note_id, str) or not is_local_iri(note_id):
        return None
    try:
        match = resolve(urlparse(note_id).path)
    except Resolver404:
        return None
    return str(match.kwargs["note_uuid"]) if match.url_name == "note_object" else None


def _open_to_all(addressing: dict) -> bool:
    return audience_of(addressing) == PUBLIC_AUDIENCE


def _collections(note_uuid, likes: int, shares: int, *, open_to_all: bool) -> dict:
    def address(route):
        return absolute_url(reverse(route, args=[note_uuid]))

    replies = {"id": address("note_replies"), "type": "Collection"}
    if open_to_all:
        # Mastodon reads an inline collection with neither ``first`` nor ``items`` as empty. A page
        # given by address leads a copy kept elsewhere to the answers as they stand.
        replies["first"] = f"{replies['id']}?page=1"
    return {
        "likes": {"id": address("note_likes"), "type": "Collection", "totalItems": likes},
        "shares": {"id": address("note_shares"), "type": "Collection", "totalItems": shares},
        "replies": replies,
    }


def likes_of(note_id: str) -> list[dict]:
    """Return the Likes a note of ours has, from elsewhere as they were sent, then from here."""
    here = (
        FediReaction.objects.filter(kind=FediReaction.LIKE, object_id=note_id)
        .select_related("actor")
        .order_by("created_at", "pk")
    )
    return [
        *FediLike.objects.filter(parent_note_id=note_id)
        .order_by("created_at")
        .values_list("raw", flat=True),
        *(
            {"id": like.ap_id, "type": "Like", "actor": like.actor.actor_id, "object": note_id}
            for like in here
        ),
    ]


def public_shares_of(note_id: str) -> list[dict]:
    """Return the boosts of a note of ours that are anyone's to see, as they were sent."""
    here = (
        FediReaction.objects.filter(
            kind=FediReaction.ANNOUNCE, object_id=note_id, activity__isnull=False
        )
        .select_related("activity")
        .order_by("created_at", "pk")
    )
    return [
        *(
            raw
            for raw in FediShare.objects.filter(parent_note_id=note_id)
            .order_by("created_at")
            .values_list("raw", flat=True)
            if _shared_openly(raw)
        ),
        # A member's boost is always public.
        *(boost.activity.payload for boost in here),
    ]


def _shared_openly(raw) -> bool:
    # A boost for its author's followers was delivered to the post's author, not ours to
    # republish. Judged by the boost's own addressing: one embedding our note carries the note's.
    return audience_of({**(raw or {}), "object": None}) == PUBLIC_AUDIENCE


def public_answers_of(note_id: str) -> list[str]:
    """Return the addresses of what answers a note openly, its answers' answers left out."""
    return list(
        FediReply.objects.readable_by(None)
        .filter(in_reply_to=note_id, deleted_at__isnull=True)
        .order_by("published", "pk")
        .values_list("ap_id", flat=True)
    )


def reaction_counts(note_ids: Iterable[str]) -> dict[str, tuple[int, int]]:
    """Return the likes and open boosts each note has, as its collections list them."""
    note_ids = list(note_ids)
    likes = Counter(
        dict(
            FediLike.objects.filter(parent_note_id__in=note_ids)
            .order_by()
            .values("parent_note_id")
            .annotate(count=Count("id"))
            .values_list("parent_note_id", "count")
        )
    )
    shares = Counter(
        note_id
        for note_id, raw in FediShare.objects.filter(parent_note_id__in=note_ids).values_list(
            "parent_note_id", "raw"
        )
        if _shared_openly(raw)
    )
    for note_id, kind, count in (
        FediReaction.objects.filter(object_id__in=note_ids)
        .exclude(kind=FediReaction.ANNOUNCE, activity__isnull=True)
        .order_by()
        .values("object_id", "kind")
        .annotate(count=Count("id"))
        .values_list("object_id", "kind", "count")
    ):
        (likes if kind == FediReaction.LIKE else shares)[note_id] += count
    return {note_id: (likes[note_id], shares[note_id]) for note_id in note_ids}
