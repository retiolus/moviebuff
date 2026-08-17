"""Serve a Note under its own id, as a document that stands on its own.

A note delivered to a peer travels inside a Create, and inherits that activity's
context. Dereferenced under its own id it has no wrapper to inherit from, so the
context has to be part of it — Mastodon drops a body without one before parsing
it, which is enough to make a permalink unresolvable and a reply unthreadable.
"""

from __future__ import annotations

from django.urls import reverse

from fedi.utils import absolute_url

AS2 = "https://www.w3.org/ns/activitystreams"

# Spelled the way the movie object spells its own extensions: a namespace only
# means anything if the same term means the same thing on every instance.
MOVIEBUFF_NS = "https://moviebuff.social/ns#"

NOTE_CONTEXT = [
    AS2,
    {
        "moviebuff": MOVIEBUFF_NS,
        "movie": "moviebuff:movie",
        "movieAction": "moviebuff:movieAction",
        "rating": "moviebuff:rating",
        "review": "moviebuff:review",
    },
]


def note_document(note: dict) -> dict:
    """Return a stored Note ready to be served under its own id."""
    if not note or "@context" in note:
        return note
    # Kept first, where a reader looks for it.
    return {"@context": NOTE_CONTEXT, **note}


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
