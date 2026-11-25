"""Turn a Jellyfin library dump into entries: what a media server knows, saved from the browser.

Episodes fold into their seasons. A favourite is a watchlist intention on a film or series only.
"""

from __future__ import annotations

import datetime
import json

from django.utils import timezone

from connectors.plugin_payload import moment, normalise_id
from moviebuff.catalogues import MOVIE, TV

from . import WATCHED as SHELF_WATCHED
from . import WATCHLIST as SHELF_WATCHLIST
from . import Entry

# The whole document is parsed at once: cap what is read; a few thousand titles run to a few MB.
MAX_BYTES = 64 * 1024 * 1024

# Jellyfin grades out of ten and this project out of five: every grade halves exactly.
RATING_SCALE = 2.0
MAX_RATING = 10.0

# A season row is never an entry but is read for one figure: how many episodes it holds, to count
# played ones against.
MOVIE_TYPE = "Movie"
SERIES_TYPE = "Series"
SEASON_TYPE = "Season"
EPISODE_TYPE = "Episode"


def read(fileobj) -> list[Entry] | None:
    """Return one entry per title the dump names, or ``None`` if it is not one."""
    items = _items(fileobj)
    if items is None:
        return None
    entries = []
    for item in items:
        kind = item.get("Type")
        if kind not in (MOVIE_TYPE, SERIES_TYPE):
            continue
        entry = _title_entry(item, MOVIE if kind == MOVIE_TYPE else TV)
        if entry is not None:
            entries.append(entry)
    entries.extend(_seasons(items))
    return entries


def _items(fileobj) -> list[dict] | None:
    """Return the library rows a dump holds, or ``None`` when it is not one.

    Both the server's ``Items`` answer and a bare list are read.
    """
    try:
        body = fileobj.read(MAX_BYTES + 1)
    except OSError:
        return None
    if len(body) > MAX_BYTES:
        return None
    try:
        payload = json.loads(body)
    except ValueError:
        return None
    if isinstance(payload, dict):
        payload = payload.get("Items")
    if not isinstance(payload, list):
        return None
    items = [item for item in payload if isinstance(item, dict)]
    if payload and not any("Type" in item for item in items):
        return None
    return items


def _title_entry(item, kind) -> Entry | None:
    """Return what one row says about a title, or ``None`` when it says nothing.

    Owning a copy has no shelf: untouched rows would bury the few that say something.
    """
    item_id = normalise_id(item.get("Id"))
    if not item_id:
        return None
    data = _object(item.get("UserData"))
    rating = _rating(data.get("Rating"))
    shelf = _shelf(bool(data.get("Played")), bool(data.get("IsFavorite")))
    if not shelf and rating is None:
        return None
    return Entry(
        source_ref=item_id,
        kind=kind,
        title=_text(item.get("Name")),
        year=_number(item.get("ProductionYear")),
        ids=_ids(item.get("ProviderIds")),
        shelf=shelf,
        rating=rating,
        watched_date=_played_on(data.get("LastPlayedDate")),
    )


def _seasons(items) -> list[Entry]:
    """Return one entry per season the dump holds played episodes of."""
    series = {
        normalise_id(item.get("Id")): item for item in items if item.get("Type") == SERIES_TYPE
    }
    seasons: dict[tuple[str, int], dict] = {}
    folded: dict[tuple[str, int], dict] = {}
    for item in items:
        kind = item.get("Type")
        if kind == EPISODE_TYPE:
            _fold(folded, item)
        elif kind == SEASON_TYPE:
            number = _number(item.get("IndexNumber"))
            if number is not None:
                seasons[(_series_key(item), number)] = item
    entries = []
    for key, found in folded.items():
        entry = _season_entry(*key, found, series.get(key[0]), seasons.get(key))
        if entry is not None:
            entries.append(entry)
    return entries


def _fold(folded, item):
    """Count one episode into its season, if it says which.

    Left out without a season number: read as a series it would declare it all watched.
    """
    season_number = _number(item.get("ParentIndexNumber"))
    if season_number is None:
        return
    data = _object(item.get("UserData"))
    key = (_series_key(item), season_number)
    found = folded.setdefault(
        key,
        {
            "title": "",
            "watched": 0,
            "total": 0,
            "watched_date": None,
            "numbers": [],
        },
    )
    found["total"] += 1
    found["title"] = found["title"] or _text(item.get("SeriesName"))
    if data.get("Played"):
        found["watched"] += 1
        number = _number(item.get("IndexNumber"))
        if number is not None:
            found["numbers"].append(number)
        played_on = _played_on(data.get("LastPlayedDate"))
        found["watched_date"] = _later(found["watched_date"], played_on)


def _series_key(item) -> str:
    """What counts as the same series across a dump: the server's id, else the name (never two
    nameless series merged).
    """
    return normalise_id(item.get("SeriesId")) or _text(item.get("SeriesName")).casefold()


def _season_entry(series_key, season_number, found, series, season) -> Entry | None:
    """Return the season a run of episodes amounts to, or ``None`` if it is silent.

    The total is the season's row, else the episode rows (a fetch carries only played ones).
    """
    series = series or {}
    watched = found["watched"]
    if not watched:
        # Nothing played, and only a show can be meant to watch: nothing to say.
        return None
    total = max(_number((season or {}).get("ChildCount")) or found["total"], watched)
    shelf = _shelf(watched >= total, False)
    numbers = sorted(found["numbers"])
    return Entry(
        # The season has no id in a dump of episodes: named by what folded it, stable across two
        # dumps of one library.
        source_ref=f"{series_key}:s{season_number}",
        kind=TV,
        title=_text(series.get("Name")) or found["title"],
        year=_number(series.get("ProductionYear")),
        ids=_ids(series.get("ProviderIds")),
        shelf=shelf,
        watched_date=found["watched_date"],
        episodes_watched=watched,
        episodes_total=total,
        season_number=season_number,
        episode_numbers=tuple(numbers) if len(numbers) == watched else (),
    )


def _shelf(played, favourite) -> str:
    """The standing a media server's two flags amount to: both played and starred is watched."""
    if played:
        return SHELF_WATCHED
    if favourite:
        return SHELF_WATCHLIST
    return ""


def _played_on(value) -> datetime.date | None:
    """Read a play stamp as the day the member would say they watched it.

    Stamps are UTC: a film ended at 00:30 in Paris is stamped the evening before.
    """
    stated = _text(value)
    try:
        return datetime.date.fromisoformat(stated)
    except ValueError:
        pass
    try:
        played_at = moment(stated)
        return timezone.localdate(played_at) if played_at is not None else None
    # A moment at the edge of the calendar has no local day.
    except OverflowError:
        return None


def _ids(provider_ids) -> dict:
    """Return the catalogue numbers a row names, lowercased (``Tmdb`` and ``TMDB`` both occur),
    all kept.
    """
    if not isinstance(provider_ids, dict):
        return {}
    found: dict[str, str] = {}
    for provider, value in provider_ids.items():
        name = str(provider).strip().lower()
        number = str(value).strip() if value is not None else ""
        if name and number and name not in found:
            found[name] = number
    return found


def _rating(value) -> float | None:
    """Return the grade out of five, or ``None`` when the member gave none."""
    try:
        rating = float(value)
    except (TypeError, ValueError):
        return None
    if not 0 < rating <= MAX_RATING:
        return None
    return rating / RATING_SCALE


def _number(value) -> int | None:
    """Read a whole number the dump may simply not carry."""
    try:
        return int(value)
    except (TypeError, ValueError, OverflowError):
        return None


def _text(value) -> str:
    return value.strip() if isinstance(value, str) else ""


def _object(value) -> dict:
    return value if isinstance(value, dict) else {}


def _later(current, other) -> datetime.date | None:
    """Keep the last day the member watched anything in this season: it finished when its last
    episode did.
    """
    if other is None:
        return current
    if current is None:
        return other
    return max(current, other)
