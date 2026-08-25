"""Read what a member's Jellyfin server says happened, in this project's words.

A media server knows that a file was played. This catalogue knows that a member
watched a film. The two facts look alike and are not the same one, and holding
them apart is the whole of this module: the PascalCase keys, the guids written
without their dashes, the seven digits after the second and the grades out of
ten all stop here, and what leaves is a :class:`Watch` — what happened, said the
way the rest of this server says it.

What speaks on the other side is not Jellyfin itself but a plugin nobody
maintains on its behalf, so its payload is a habit rather than a specification
and may gain a verb between two of its releases. Nothing here refuses an event
it has not heard of: an unknown verb or item type comes back with that field
empty, so the member's panel can show what arrived and say why it was passed
over, which is worth more to them than a silence. Only a body that is not this
plugin's speech at all — unreadable, not a mapping, naming no event — comes back
as nothing.

Nothing is decided here either. Which title in the catalogue that was, whether
this member wants it marked, whether the same event already arrived an hour ago:
all of it belongs to the app holding the connection, and none of it belongs to a
reader of somebody else's JSON.
"""

from __future__ import annotations

import datetime
import json
from dataclasses import dataclass, field

# What the server says was done. The plugin serialises a .NET enum as a string,
# so these arrive capitalised — "MarkPlayed", "Scrobble" — and taking the case
# out is all it takes to reach the name used here. Scrobble is the one that
# matters: it fires once, when playback passes nine tenths of the runtime.
PLAY = "play"
PAUSE = "pause"
RESUME = "resume"
STOP = "stop"
SCROBBLE = "scrobble"
PROGRESS = "progress"
MARK_PLAYED = "markplayed"
MARK_UNPLAYED = "markunplayed"
RATE = "rate"

EVENTS = frozenset(
    {PLAY, PAUSE, RESUME, STOP, SCROBBLE, PROGRESS, MARK_PLAYED, MARK_UNPLAYED, RATE}
)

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
    """Return what one webhook body says, or ``None`` if it is not one of these.

    Read as far as the payload goes and no further. An event this server has
    never heard of, an item type it has no shelf for, a payload with no item at
    all: none of those is a failure, because all of them are a member's server
    talking to us, and the connection panel is there to tell them what came and
    what became of it.
    """
    payload = _payload(body)
    if payload is None:
        return None
    item = _mapping(payload.get("Item"))
    user = _mapping(payload.get("User"))
    user_data = _mapping(item.get("UserData"))
    kind = _known(item.get("Type"), ITEM_KINDS)
    return Watch(
        event=_known(payload.get("Event"), EVENTS),
        item_kind=kind,
        remote_user_id=normalise_id(user.get("Id")),
        remote_user_name=_text(user.get("Name")),
        item_id=normalise_id(item.get("Id")),
        title=_text(item.get("Name")),
        year=_number(item.get("ProductionYear")),
        ids=_ids(item),
        # The show's own numbers travel beside an episode and nowhere else, so
        # asking for them anywhere else would be reading a field that is not
        # there, or worse, one that means something else.
        series_ids=_ids(_mapping(payload.get("Series"))) if kind == EPISODE_ITEM else {},
        series_title=_series_title(payload, item),
        season_number=_season_number(item, kind),
        episode_number=_number(item.get("IndexNumber")) if kind == EPISODE_ITEM else None,
        played=_flag(user_data.get("Played")),
        favourite=_flag(user_data.get("IsFavorite")),
        played_at=moment(user_data.get("LastPlayedDate")),
        rating=_rating(user_data.get("Rating")),
    )


def normalise_id(value) -> str:
    """Reduce a Jellyfin identifier to the one spelling this server compares.

    The same guid arrives as thirty-two hex characters from the webhook and cut
    by dashes from the REST API, and the case of its letters is nobody's
    promise. Pairing a member to their account on the other side is a comparison
    of these, so they are made to agree before anyone compares them.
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
    member uploads. The two have to agree on which day a play happened, and they
    only do if they read the field the same way.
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


def _payload(body):
    """Return the mapping a body holds, or ``None`` when it is not this plugin's.

    ``Event`` is the one key every payload carries whatever it is about, which
    is how a stray POST — a monitor's health check, another service's hook aimed
    at an address it read somewhere — is told apart from a real one. The nesting
    is worth a word too: a body of nothing but open brackets is a legal JSON
    document right up to the point where reading it exhausts the stack, and this
    is handed bodies from the open internet.
    """
    try:
        payload = json.loads(body)
    except (TypeError, ValueError, RecursionError):
        return None
    if not isinstance(payload, dict) or "Event" not in payload:
        return None
    return payload


def _series_title(payload, item) -> str:
    """Name the show, from whichever half of the payload knows it.

    A whole ``Series`` object travels beside an episode, but only when the
    server had one to hand; the episode itself carries the name in a field of
    its own, which is why that one stands behind as the answer of last resort.
    """
    return _text(_mapping(payload.get("Series")).get("Name")) or _text(item.get("SeriesName"))


def _season_number(item, kind) -> int | None:
    """Read which season the item belongs to, or is.

    An episode hangs under its season and so carries the season as its parent's
    number; a season hangs under the show and is its own number. Reading the
    same key for both would file season two as episode two.
    """
    if kind == EPISODE_ITEM:
        return _number(item.get("ParentIndexNumber"))
    if kind == SEASON_ITEM:
        return _number(item.get("IndexNumber"))
    return None


def _ids(node) -> dict:
    """Return the catalogue numbers an item carries, keyed the way this server keys them.

    Jellyfin capitalises the name of each catalogue and this project does not,
    and the capitalisation is not even a promise between two servers — ``Tmdb``
    from one, ``TMDB`` from a plugin that wrote the field itself. Lowercasing is
    what makes the two agree. A number left empty is dropped rather than kept as
    an empty string, since a catalogue named without a number is not an identity.
    """
    found = {}
    for name, value in _mapping(node.get("ProviderIds")).items():
        catalogue = _text(name).lower()
        number = "" if value is None else str(value).strip()
        if catalogue and number:
            found[catalogue] = number
    return found


def _rating(value) -> float | None:
    """Read a Jellyfin grade, which is out of ten, as one out of five.

    A zero is the absence of a grade rather than the lowest one — this scale
    starts above it — so it comes back as nothing said instead of as a member
    who hated the film. Anything past the top of the scale is held there rather
    than refused: a grade too high is still a member saying they loved it.
    """
    try:
        rating = float(value)
    except (TypeError, ValueError):
        return None
    if rating <= 0:
        return None
    return min(rating / RATING_SCALE, MAX_RATING)


def _known(value, allowed) -> str:
    """Return the word when this server knows it, and ``""`` when it does not."""
    word = _text(value).lower()
    return word if word in allowed else ""


def _flag(value) -> bool | None:
    """Read a yes or a no, keeping "the server did not say" apart from "no"."""
    return value if isinstance(value, bool) else None


def _number(value) -> int | None:
    try:
        return int(value)
    except (TypeError, ValueError):
        return None


def _text(value) -> str:
    return value.strip() if isinstance(value, str) else ""


def _mapping(value) -> dict:
    return value if isinstance(value, dict) else {}
