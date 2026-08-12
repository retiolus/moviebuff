"""Serve a Note under its own id, as a document that stands on its own.

A note delivered to a peer travels inside a Create, and inherits that activity's
context. Dereferenced under its own id it has no wrapper to inherit from, so the
context has to be part of it — Mastodon drops a body without one before parsing
it, which is enough to make a permalink unresolvable and a reply unthreadable.
"""

from __future__ import annotations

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
