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

from django.urls import reverse

from fedi.utils import AP_CONTEXT, absolute_url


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
    entry a mark already carries — a reader looking for the work takes the one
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
