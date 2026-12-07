"""Read what MovieBuff's own Jellyfin plugin says happened, in this project's words.

An unknown ``version`` is refused: old plugins keep running, so fields never change meaning.
"""

from __future__ import annotations

import datetime
import json
from dataclasses import dataclass, field

# Playing through and ticking by hand are two verbs: the member has two switches.
SCROBBLE = "scrobble"
MARK_PLAYED = "markplayed"
MARK_UNPLAYED = "markunplayed"
RATE = "rate"
# Jellyfin keeps a like as a rating of 10 and a dislike as 1: neither is a grade.
LIKE = "like"
LIKE_RATINGS = (10, 1)

MOVIE_ITEM = "movie"
EPISODE_ITEM = "episode"
# Season and series arrive when a member marks a whole thing at once.
SEASON_ITEM = "season"
SERIES_ITEM = "series"

# Jellyfin grades out of ten, this project out of five.
RATING_SCALE = 2
MAX_RATING = 5.0

# Any other version is refused whole: an older server must not act on two thirds of a newer
# document.
VERSION = 1

# The plugin's words to ours, one table: a verb added on that side is passed over, not misread.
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

    ``played`` and ``favourite`` are ``None`` with no user data: a pause is not an unwatching.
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


def read(body, *, likes: bool = True) -> Watch | None:
    """Return what one of our plugin's events says, or ``None`` if it is not one.

    An event it does not act on is a :class:`Watch` with an empty ``event``. ``likes`` is off for
    a document said on Plex's behalf: Plex grades out of ten, so its 10 is five stars.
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

    event = SAID.get(said, "")
    if likes and event == RATE and _raw_rating(state.get("rating")) in LIKE_RATINGS:
        event = LIKE

    return Watch(
        event=event,
        item_kind=kind,
        remote_user_id=normalise_id(payload.get("user_id")),
        remote_user_name=_text(payload.get("user_name")),
        # The plugin sends no item id: an id meaningful in one server is no use to a catalogue.
        # This names the thing itself, so two events on one film in one day are one viewing.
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
    """Name the thing an event is about from catalogue numbers, falling back on the title.

    Not the server's own id: a rebuilt library would write one evening twice.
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
    """Return the catalogue numbers keyed as this project keys them, lowercased: provider
    capitalisation is no promise.
    """
    if not isinstance(node, dict):
        return {}
    return {
        str(key).lower(): str(value)
        for key, value in node.items()
        if key and value not in (None, "")
    }


def _raw_rating(value) -> float | None:
    """Return the rating out of ten as sent, or ``None`` when it is not a number."""
    if value is None or isinstance(value, bool):
        return None
    try:
        return float(value)
    except (TypeError, ValueError):
        return None


def _rating(value) -> float | None:
    """Return the grade out of five, from a media server that grades out of ten."""
    rating = _raw_rating(value)
    if rating is None or rating <= 0:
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
    """Reduce a Jellyfin identifier to one spelling: the plugin sends 32 hex characters, the REST
    API dashes, case is no promise.
    """
    if value is None:
        return ""
    return "".join(str(value).split()).replace("-", "").lower()


def moment(value) -> datetime.datetime | None:
    """Read when the item was last played, always as a UTC instant.

    .NET ISO 8601 has seven fractional digits; no offset means UTC. Shared with the library dump.
    """
    if not isinstance(value, str) or not value.strip():
        return None
    try:
        stamp = datetime.datetime.fromisoformat(value.strip())
        if stamp.tzinfo is None:
            stamp = stamp.replace(tzinfo=datetime.UTC)
        return stamp.astimezone(datetime.UTC)
    # A moment at the edge of the calendar has no UTC counterpart.
    except (ValueError, OverflowError):
        return None
