"""What a card shows, as opposed to what a note says to the Fediverse.

A note's ``content`` is written for a reader whose server knows nothing about
movies: it names the title again, spells the grade out in stars and ends on
hashtags, because ``content`` is the only thing such a server will render.  The
same note carries the grade, the text and the day of the viewing as fields of
their own, and between MovieBuff servers those are what a card is built from.
The sentence written for the Fediverse is left to the Fediverse, and nothing on
the card is said twice.

A note with no MovieBuff structure to it — anything reaching us from a server
that does not run MovieBuff — has only its sentence, and its sentence is what it
gets.
"""

from __future__ import annotations

import re
from urllib.parse import urlparse

from django.urls import reverse
from django.utils.dateparse import parse_date
from django.utils.safestring import mark_safe

from .services.movies import (
    ACTION_FIELD,
    KNOWN_ACTIONS,
    MOVIE_TYPE,
    WATCHED,
    WATCHLIST,
    rating_of,
    release_date_of,
    watched_date_of,
)
from .utils import sanitize_remote_html
from .utils_remote import localize_movie_links

# What a note that records nothing we understand is: a note, and only that.
NOTE = "note"

# Notes written before ``ACTION_FIELD`` say it only in the sentence they carry,
# and a note is rewritten only when its grade or its text changes — so the whole
# of what is already federated has to be read the old way.  Both patterns are
# matched against the first line alone: that is where we put them, and a review
# is free to contain the same words without meaning them.
_LEGACY_DATE = re.compile(r"\bon (\d{4}-\d{2}-\d{2})\.")

MAX_REVIEW_CHARS = 2000


def _first_line(content: str | None) -> str:
    return (content or "").split("<br>", 1)[0]


def note_action(obj: dict) -> str:
    """Return what the note records: a viewing, a watchlist entry, or neither."""
    declared = obj.get(ACTION_FIELD)
    if isinstance(declared, str) and declared.lower() in KNOWN_ACTIONS:
        return declared.lower()
    opening = _first_line(obj.get("content")).lower()
    if "watchlist" in opening:
        return WATCHLIST
    if "watched" in opening:
        return WATCHED
    # A note that says nothing we understand is still a note.
    return NOTE


def note_watched_date(obj: dict):
    """Return the day the note says the movie was seen on."""
    day = watched_date_of(obj)
    if day is not None:
        return day
    match = _LEGACY_DATE.search(_first_line(obj.get("content")))
    return parse_date(match.group(1)) if match else None


def note_review(obj: dict) -> str:
    """Return the text a note carries, as the plain text it is sent as."""
    review = obj.get("review")
    if not isinstance(review, str):
        return ""
    return review.strip()[:MAX_REVIEW_CHARS]


def note_movie(obj: dict) -> tuple[str, str]:
    """Return the name and address of the movie a note links to.

    ``movie_tag`` puts both on every note we emit, so a movie we do not hold
    locally can still be named and pointed at rather than left blank.
    """
    tags = obj.get("tag")
    if not isinstance(tags, list):
        return "", ""
    for tag in tags:
        if not isinstance(tag, dict) or tag.get("type") != MOVIE_TYPE:
            continue
        name = tag.get("name")
        href = tag.get("href")
        return (
            name if isinstance(name, str) else "",
            href if isinstance(href, str) else "",
        )
    return "", ""


def card_state(action: str) -> str:
    """Return what the card says the movie is to whoever posted it.

    Two states, because a movie is one of two things to somebody: seen, or on the
    list. A grade is not a third — it is a value the viewing carries, and the
    stars beside the badge already say it. A note we cannot classify claims
    nothing about the movie at all.
    """
    return action if action in (WATCHED, WATCHLIST) else ""


def _attachment_url(obj: dict) -> str:
    """Return the first attachment URL an ActivityPub object carries."""
    attachments = obj.get("attachment")
    if isinstance(attachments, list) and attachments:
        first = attachments[0]
        if isinstance(first, dict):
            url = first.get("url")
            return url if isinstance(url, str) else ""
    return ""


def build_card(
    obj: dict,
    *,
    movie=None,
    created=None,
    replies: int = 0,
    visibility: str = "",
    author_handle: str = "",
    author_url: str = "",
) -> dict:
    """Return everything a card needs, read from the note's fields.

    ``movie`` is this server's row for the movie, when it has one.  Without it
    the note still names the movie it is about, and the card says so rather than
    falling back to printing the note's markup as a title.
    """
    action = note_action(obj)
    note_id = obj.get("id") or ""
    movie_page = reverse("movie_details", args=[movie.id]) if movie else ""

    tag_name, tag_href = note_movie(obj)
    if movie:
        released = release_date_of(movie)
        year = released.year if released else None
        headline = f"{movie.title} ({year})" if year else movie.title
        href = movie_page
    else:
        headline = tag_name
        href = tag_href or obj.get("url") or note_id

    rating = rating_of(obj)
    review = note_review(obj)
    watched_date = note_watched_date(obj)

    # The sentence is shown when the card would otherwise have nothing to say:
    # a note we cannot classify, and a note whose fields are all empty — an
    # older peer's, or one from a server that never filled them in.
    speaks_for_itself = bool(headline or rating is not None or review or watched_date)
    content_html = ""
    if action == NOTE or not speaks_for_itself:
        content_html = mark_safe(
            localize_movie_links(
                sanitize_remote_html(obj.get("content") or ""), movie_page
            )
        )

    return {
        "action": action,
        "state": card_state(action),
        "headline": headline,
        "href": href,
        "poster": movie.poster_url_small if movie else _attachment_url(obj),
        "rating": rating,
        "review": review,
        "watched_date": watched_date,
        "content_html": content_html,
        "note_id": note_id,
        "replies": replies,
        "created": created,
        "visibility": (visibility or "").lower(),
        "author_handle": author_handle,
        "author_url": author_url,
        "movie_id": getattr(movie, "id", None),
    }


def remote_author(actor_id: str | None, username: str | None) -> tuple[str, str]:
    """Return the handle and local profile path of a peer's account."""
    host = urlparse(actor_id or "").hostname or ""
    if not host or not username:
        return (f"@{username}" if username else ""), ""
    return f"@{username}", reverse("remote_profile", args=[host, username])
