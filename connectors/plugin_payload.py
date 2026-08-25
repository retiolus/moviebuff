"""Read what MovieBuff's own Jellyfin plugin says happened, in this project's words.

A media server knows that a file was played. This catalogue knows that a member
watched a film. The two facts look alike and are not the same one, and holding
them apart is the whole of this module: the guids written without their dashes,
the seven digits after the second and the grades out of ten all stop here, and
what leaves is a :class:`Watch` — what happened, said the way the rest of this
server says it.

What used to stand beside this was a reader for a third party's webhook, and the
difference is worth stating because it is why that one is gone. Its payload was
nobody's specification: it gained a verb between two of its releases, it named a
film by a title and a year, and it threw away every reason a media server saves
user data for except two — which is why favourites could never be honoured live
and why a switch on the settings page had to say so. This document is written on
both sides of the wire by the same hand. Nothing is guessed from a title, no
capitalisation is tried three ways, and an episode arrives carrying its series'
own catalogue numbers rather than a hope that this side can find them.

``version`` is the field that earns its place. A copy of the plugin installed on
somebody's server goes on running against a MovieBuff months newer, on a machine
nobody here can reach — so a document may gain fields and none may ever change
meaning, and this refuses a version it was not written for rather than reading it
optimistically. A reader that guessed would eventually write somebody's shelves
from a document it had misunderstood.

Nothing is decided here. Which title in the catalogue that was, whether this
member wants it marked, whether the same event already arrived an hour ago: all
of it belongs to the app holding the connection, and none of it belongs to a
reader of a document.
"""

from __future__ import annotations

import datetime
import json
from dataclasses import dataclass, field

# What happened, in this project's vocabulary rather than the plugin's. Playing
# something through and ticking it by hand are two verbs and not one, because a
# member is offered two switches and may accept either without the other.
SCROBBLE = "scrobble"
MARK_PLAYED = "markplayed"
MARK_UNPLAYED = "markunplayed"
RATE = "rate"

EVENTS = frozenset({SCROBBLE, MARK_PLAYED, MARK_UNPLAYED, RATE})

# What it was done to. A film and an episode are what this catalogue can act on;
# a season and a series arrive when a member marks a whole thing at once, and are
# named so that the panel can say so rather than call them an unknown item.
MOVIE_ITEM = "movie"
EPISODE_ITEM = "episode"
SEASON_ITEM = "season"
SERIES_ITEM = "series"

ITEM_KINDS = frozenset({MOVIE_ITEM, EPISODE_ITEM, SEASON_ITEM, SERIES_ITEM})

# Jellyfin grades out of ten, this project out of five.
RATING_SCALE = 2
MAX_RATING = 5.0

# The one shape this understands. A document saying anything else is refused
# whole, which is the honest answer: a newer plugin talking to an older server
# should be told the server cannot read it, not have two thirds of its meaning
# acted on.
VERSION = 1

# What the plugin calls things, and what this project calls the same things. One
# table rather than a branch, so a verb added on that side leaves an event this
# reader passes over instead of one it misreads.
SAID = {
    "watched": SCROBBLE,
    "marked_watched": MARK_PLAYED,
    "marked_unwatched": MARK_UNPLAYED,
    "rated": RATE,
}

ITEMS = {
    "Movie": MOVIE_ITEM,
    "Series": SERIES_ITEM,
    "Season": SEASON_ITEM,
    "Episode": EPISODE_ITEM,
}


@dataclass(frozen=True)
class Watch:
    """One thing a member's media server says they did, and what they did it to.

    Every field holds what the payload held and nothing is guessed from the rest
    of it. ``played`` and ``favourite`` are ``None`` when the event carried no
    user data at all, which is a different answer from ``False``: the first says
    the server told us nothing, the second that it told us the member has not
    watched this. Flattening the two would turn a pause into an unwatching.

    ``ids`` are the numbers the media server keeps for the item itself. For an
    episode they name that episode, which few catalogues can resolve, so
    ``series_ids`` carries the show's own numbers and the two below say which
    episode of it. Which title in this catalogue that is remains the caller's
    question; this only hands over what the other side knew.
    """

    event: str = ""
    item_kind: str = ""
    remote_user_id: str = ""
    remote_user_name: str = ""
    item_id: str = ""
    title: str = ""
    year: int | None = None
    ids: dict = field(default_factory=dict)
    series_ids: dict = field(default_factory=dict)
    series_title: str = ""
    season_number: int | None = None
    episode_number: int | None = None
    played: bool | None = None
    favourite: bool | None = None
    played_at: datetime.datetime | None = None
    rating: float | None = None

    @property
    def is_movie(self) -> bool:
        return self.item_kind == MOVIE_ITEM


def read(body) -> Watch | None:
    """Return what one of our own plugin's events says, or ``None`` if it is not one.

    ``None`` is reserved for a body this reader has no business with at all — not
    JSON, not a mapping, not this document, not this version. An event it does
    understand but this project does not act on comes back as a
    :class:`Watch` with an empty ``event``, so the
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
        event=SAID.get(said, ""),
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


def normalise_id(value) -> str:
    """Reduce a Jellyfin identifier to the one spelling this server compares.

    The same guid arrives as thirty-two hex characters from the plugin and cut by
    dashes from the REST API, and the case of its letters is nobody's promise.
    Pairing a member to their account on the other side is a comparison of these,
    so they are made to agree before anyone compares them.
    """
    if value is None:
        return ""
    return "".join(str(value).split()).replace("-", "").lower()


def moment(value) -> datetime.datetime | None:
    """Read when the item was last played, always as an instant in UTC.

    Jellyfin writes .NET's own ISO 8601: seven digits after the second where the
    standard library writes six, and a trailing ``Z`` where it writes an offset.
    Python has read both since 3.11, dropping the precision it has no room for,
    so the only work left here is to insist on the timezone — a stamp that
    carries no offset at all is stating UTC, because that is what Jellyfin
    stores, and a naive datetime downstream is a bug waiting for a member in
    another timezone.

    Named rather than kept private because the same stamp reaches this server by
    two roads: live, through the payload above, and later, in a library dump the
    member uploads — which is why :mod:`imports.sources.jellyfin` reads it from
    here rather than keeping a second copy. The two have to agree on which day a
    play happened, and they only do if they read the field the same way.
    """
    if not isinstance(value, str) or not value.strip():
        return None
    try:
        stamp = datetime.datetime.fromisoformat(value.strip())
    except ValueError:
        return None
    if stamp.tzinfo is None:
        stamp = stamp.replace(tzinfo=datetime.UTC)
    return stamp.astimezone(datetime.UTC)
