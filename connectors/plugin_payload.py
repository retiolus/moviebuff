"""Read what MovieBuff's own Jellyfin plugin says happened.

Next door, :mod:`connectors.jellyfin_payload` reads a third party's webhook — a
payload nobody wrote down, which gains a verb between two of its releases and
throws away every reason a media server saves user data for except two. This one
reads a document written on both sides of the wire by the same hand, and the
difference shows in what it does not have to do: nothing is guessed from a
title, no capitalisation is tried three ways, and an episode arrives carrying its
series' own catalogue numbers rather than a hope that this one can find them.

What both produce is the same :class:`~connectors.jellyfin_payload.Watch`, so
everything downstream is written once. That is deliberate and it is the reason
this is a second reader rather than a second road: which plugin a member happens
to run is a fact about their machine, and it should stop mattering at the edge.

``version`` is the field that earns its place. A copy of the plugin installed on
somebody's server goes on running against a MovieBuff months newer, on a machine
nobody here can reach — so a document may gain fields and none may ever change
meaning, and this refuses a version it was not written for rather than reading it
optimistically. A reader that guessed would eventually write somebody's shelves
from a document it had misunderstood.
"""

from __future__ import annotations

import json

from .jellyfin_payload import (
    EPISODE_ITEM,
    MARK_UNPLAYED,
    MOVIE_ITEM,
    RATE,
    SCROBBLE,
    SEASON_ITEM,
    SERIES_ITEM,
    Watch,
    moment,
    normalise_id,
)

# The one shape this understands. A document saying anything else is refused
# whole, which is the honest answer: a newer plugin talking to an older server
# should be told the server cannot read it, not have two thirds of its meaning
# acted on.
VERSION = 1

# What the plugin calls things, and what this project calls the same things. The
# plugin says what happened in the plainest words it can, and the translation is
# one table rather than a branch, so a verb added on that side leaves an event
# this reader passes over instead of one it misreads.
EVENTS = {
    # Played through, whether by reaching the end or by being marked. Both mean
    # the same thing to a catalogue, and the plugin has already decided which of
    # its own reasons amount to it.
    "played": SCROBBLE,
    "unplayed": MARK_UNPLAYED,
    "rated": RATE,
}

ITEMS = {
    "Movie": MOVIE_ITEM,
    "Series": SERIES_ITEM,
    "Season": SEASON_ITEM,
    "Episode": EPISODE_ITEM,
}


def read(body) -> Watch | None:
    """Return what one of our own plugin's events says, or ``None`` if it is not one.

    ``None`` is reserved for a body this reader has no business with at all — not
    JSON, not a mapping, not this document, not this version. An event it does
    understand but this project does not act on comes back as a
    :class:`~connectors.jellyfin_payload.Watch` with an empty ``event``, so the
    panel can show a member what arrived and say why nothing came of it.
    """
    payload = _payload(body)
    if payload is None:
        return None
    if payload.get("version") != VERSION:
        return None
    said = payload.get("event")
    if not isinstance(said, str):
        return None

    item = _mapping(payload.get("item"))
    state = _mapping(payload.get("state"))
    series = _mapping(item.get("series"))
    kind = ITEMS.get(_text(item.get("type")), "")

    return Watch(
        event=EVENTS.get(said, ""),
        item_kind=kind,
        remote_user_id=normalise_id(payload.get("user_id")),
        remote_user_name=_text(payload.get("user_name")),
        # The plugin sends no id of its own for the item, and deliberately: an id
        # that means something only inside one media server is no use to a
        # catalogue, and the numbers that are of use travel in their own field.
        # What this names is the thing itself, so that two events about one film
        # on one day are recognised as one viewing.
        item_id=_reference(item, series, kind),
        title=_text(item.get("name")),
        year=_number(item.get("year")),
        ids=_ids(item.get("provider_ids")),
        series_ids=_ids(series.get("provider_ids")),
        series_title=_text(series.get("name")),
        season_number=_number(item.get("season")),
        episode_number=_number(item.get("episode")),
        played=_flag(state.get("played")),
        favourite=_flag(state.get("favourite")),
        played_at=moment(state.get("played_at")),
        rating=_rating(state.get("rating")),
    )


def _reference(item, series, kind) -> str:
    """Name the thing an event is about, out of what a catalogue can compare.

    Not the media server's own id. That id is a fact about one machine, so the
    same film on a rebuilt library is a different thing to it — and this string
    is what stops one evening being written twice. Built from the numbers that
    mean the same on both sides instead, falling back on the title when a library
    carries no numbers at all.
    """
    numbers = _ids(item.get("provider_ids"))
    if numbers:
        provider, value = sorted(numbers.items())[0]
        return f"{kind}:{provider}:{value}"
    shown = _ids(series.get("provider_ids"))
    if shown and kind in (EPISODE_ITEM, SEASON_ITEM):
        provider, value = sorted(shown.items())[0]
        season = _number(item.get("season"))
        episode = _number(item.get("episode"))
        return f"{kind}:{provider}:{value}:{season or 0}:{episode or 0}"
    return f"{kind}:{_text(item.get('name'))}:{_number(item.get('year')) or 0}"


def _payload(body):
    """Return the document, or ``None`` when the body is not one at all."""
    if isinstance(body, dict):
        return body
    if isinstance(body, bytes | bytearray):
        try:
            body = body.decode("utf-8")
        except UnicodeDecodeError:
            return None
    if not isinstance(body, str):
        return None
    try:
        parsed = json.loads(body)
    except ValueError:
        return None
    return parsed if isinstance(parsed, dict) else None


def _ids(node) -> dict:
    """Return the catalogue numbers, keyed the way this project keys them.

    Lowercased on the way in for the same reason the other reader does it: the
    capitalisation of a provider's name is not a promise anybody made, and a
    catalogue that compared ``Tmdb`` against ``tmdb`` would silently match
    nothing.
    """
    if not isinstance(node, dict):
        return {}
    return {
        str(key).lower(): str(value)
        for key, value in node.items()
        if key and value not in (None, "")
    }


def _rating(value) -> float | None:
    """Return the grade out of five, from a media server that grades out of ten."""
    if value is None or isinstance(value, bool):
        return None
    try:
        rating = float(value)
    except (TypeError, ValueError):
        return None
    if rating <= 0:
        return None
    return min(rating / 2, 5.0)


def _flag(value) -> bool | None:
    """Read a yes or a no, keeping "the plugin did not say" apart from "no"."""
    return value if isinstance(value, bool) else None


def _number(value) -> int | None:
    """Return a whole number, or nothing when it was not one."""
    if isinstance(value, bool) or value is None:
        return None
    try:
        return int(value)
    except (TypeError, ValueError):
        return None


def _text(value) -> str:
    """Return a string, and never the word ``None``."""
    return str(value) if isinstance(value, str) else ""


def _mapping(value) -> dict:
    """Return a mapping, or an empty one, so callers never test for it."""
    return value if isinstance(value, dict) else {}
