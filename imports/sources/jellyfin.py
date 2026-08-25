"""Turn a Jellyfin library dump into entries.

A dump is not an export. Nobody at Jellyfin built one for handing to a third
party: it is the answer a media server gives when a member asks it, on their own
network, for everything in their library at once — saved out of the browser and
uploaded here. So it says what a media server knows, which is what sits on a
disk and what has been played off it, rather than what a list-keeping site
records about somebody. Most of the reading below is that difference.

Jellyfin catalogues an episode. This project's entries stop at a season, because
a season is the level a member keeps a standing at, so the episodes are folded
into the ones they sit in: how many were played, out of how many the dump
carries. That count is the same thing a MyAnimeList list states outright — how
far somebody got — reached by counting rather than read off, and it is why a
library of a thousand episodes arrives here as a few dozen entries.

There is no watchlist in a media server, which holds what a member already has
rather than what they mean to find. The nearest thing to an intention it records
is a favourite, and that is what a favourite is read as here — on a film or on a
series, which are the things somebody means to watch. Not on a season, and not
from an episode: starring one episode says something about that episode, and
reading it as an intention put a whole season a member had never started onto
their watchlist. An intention about a show is recorded on the show, which is
where a member expresses one. It is also the only place a favourite can be read
at all: Jellyfin announces a great many things as they happen and starring
something is not among them, so a favourite is visible in a dump and nowhere
else.
"""

from __future__ import annotations

import datetime
import json

from django.utils import timezone

from connectors.jellyfin_payload import moment, normalise_id
from moviebuff.catalogues import MOVIE, TV

from . import WATCHED as SHELF_WATCHED
from . import WATCHLIST as SHELF_WATCHLIST
from . import Entry

# The whole document is parsed at once, so the cap is on what is read rather
# than on what the sender claimed to be sending. A library of several thousand
# titles, with an episode row apiece, runs to a few megabytes of this.
MAX_BYTES = 64 * 1024 * 1024

# Jellyfin grades out of ten and this project out of five, so every grade halves
# and none of them lands between two of this project's own half-steps.
RATING_SCALE = 2.0
MAX_RATING = 10.0

# What a row of the library says it is. A season row is never an entry of its own
# — its episodes say what the member did — but it is read for one figure nothing
# else states: how many episodes the season holds, against which the played ones
# are counted.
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

    Both shapes are read: the answer as the server sends it, with its ``Items``
    and its count around them, and the bare list somebody has already pulled out
    of that. What settles it is whether anything inside says what kind of thing
    it is, since being JSON is not what makes a file a library.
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


# --- A film, or a whole series ----------------------------------------------


def _title_entry(item, kind) -> Entry | None:
    """Return what one row says about a title, or ``None`` when it says nothing.

    A library is mostly things nobody has touched — that is what a library is for
    — and a row the member has neither played, starred nor graded records only
    that they own a copy. This catalogue has no shelf for owning a copy, and
    filing thousands of them as an import to be reviewed would bury the handful
    of rows that do say something.
    """
    item_id = normalise_id(item.get("Id"))
    if not item_id:
        return None
    data = item.get("UserData") or {}
    rating = _rating(data.get("Rating"))
    shelf = _shelf(bool(data.get("Played")), bool(data.get("IsFavorite")))
    if not shelf and rating is None:
        return None
    return Entry(
        source_ref=item_id,
        kind=kind,
        title=(item.get("Name") or "").strip(),
        year=_number(item.get("ProductionYear")),
        ids=_ids(item.get("ProviderIds")),
        shelf=shelf,
        rating=rating,
        watched_date=_played_on(data.get("LastPlayedDate")),
    )


# --- The episodes, folded into their seasons --------------------------------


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
    """Count one episode into the season it belongs to, if it says which that is.

    An episode whose row carries no season number is left out entirely. Jellyfin
    writes one for every episode it managed to place and none for a file it could
    not, so what arrives without one is a file the member's own server does not
    know where to put — and read as a series it would say far more than that:
    landing on the show rather than on a season, one unplaceable episode declares
    the whole series watched and sweeps every episode of it. There is nothing
    lost. A series genuinely watched through says so on its own row, which the
    dump carries beside these.
    """
    season_number = _number(item.get("ParentIndexNumber"))
    if season_number is None:
        return
    data = item.get("UserData") or {}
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
    found["title"] = found["title"] or (item.get("SeriesName") or "").strip()
    if data.get("Played"):
        found["watched"] += 1
        number = _number(item.get("IndexNumber"))
        if number is not None:
            found["numbers"].append(number)
        played_on = _played_on(data.get("LastPlayedDate"))
        found["watched_date"] = _later(found["watched_date"], played_on)


def _series_key(item) -> str:
    """What counts as the same series across the episodes of a dump.

    The server's own identifier for the series, which every episode carries and
    which the series' own row can be found under. A file that has lost it — the
    server never omits it, but a file edited on the way here might — falls back
    to the name, so that two series without identifiers do not fold together into
    one season belonging to neither.
    """
    return normalise_id(item.get("SeriesId")) or (item.get("SeriesName") or "").strip().casefold()


def _season_entry(series_key, season_number, found, series, season) -> Entry | None:
    """Return the season a run of episodes amounts to, or ``None`` if it is silent.

    A season is watched when every episode of it has been played; short of that
    it claims no shelf, and says how far the member got instead. That is worth an
    entry on its own — a series abandoned at nineteen of twenty-six is a real
    thing to have recorded — which is why the count, and not the shelf, is what
    decides whether the season is spoken about at all. Nothing here reads a
    favourite: an intention about a show is recorded on the show, and one starred
    episode is not somebody saying they mean to watch the season it sits in.

    How many episodes the season holds is the season's own row when the dump
    carries one, and the number of episode rows otherwise. The difference matters
    the moment the dump is a fetch rather than a file: this server asks a member's
    Jellyfin for the episodes they *played*, so counting rows would make every
    season they had started look finished — a count equal to its own total. A
    dump saved out of a browser carries every episode instead, and there counting
    is the honest answer. The stated figure wins where there is one, and is
    raised to what was actually seen where a server states less than it sent.

    What names the series is the series' own row when the dump carries one, since
    that is where the catalogue numbers are. Without it there is only the name
    each episode repeats, and a name is enough for the matcher to work from. The
    numbers name the series and the season number says which part of it this is,
    because that is the only way round it can be said: a media server keeps no
    catalogue number for a season, and the series' one read as a season's would
    land on whichever unrelated season happened to share the figure.

    Which episodes were played is carried across as well as how many, because a
    media server is the one source that knows. A count alone is read downstream
    as the first so many of the season — right for a list that only ever says how
    far somebody got, and wrong here, where a member who kept three episodes of a
    season on disk and watched all three would have three they never saw ticked
    off instead. The numbers are only trusted when there is one for every episode
    played; short of that the count is the honest answer again.
    """
    series = series or {}
    watched = found["watched"]
    if not watched:
        # Nothing was played, and a season is not a thing a member can mean to
        # watch — only a show is. So there is nothing here to say.
        return None
    total = max(_number((season or {}).get("ChildCount")) or found["total"], watched)
    shelf = _shelf(watched >= total, False)
    numbers = sorted(found["numbers"])
    return Entry(
        # The season has no identifier of its own in a dump of episodes, so it is
        # named by what folded it. Stable across two dumps of one library, which
        # is what importing the same library twice depends on.
        source_ref=f"{series_key}:s{season_number}",
        kind=TV,
        title=(series.get("Name") or "").strip() or found["title"],
        year=_number(series.get("ProductionYear")),
        ids=_ids(series.get("ProviderIds")),
        shelf=shelf,
        watched_date=found["watched_date"],
        episodes_watched=watched,
        episodes_total=total,
        season_number=season_number,
        episode_numbers=tuple(numbers) if len(numbers) == watched else (),
    )


# --- Reading one field ------------------------------------------------------


def _shelf(played, favourite) -> str:
    """The standing a media server's two flags amount to.

    Played is the whole of what Jellyfin records about having seen something, and
    starred is the whole of what it records about caring. A title both played and
    starred is watched: the star then says the member liked it, not that they
    have still to get to it.
    """
    if played:
        return SHELF_WATCHED
    if favourite:
        return SHELF_WATCHLIST
    return ""


def _played_on(value) -> datetime.date | None:
    """Read a play stamp as the day the member would say they watched it.

    Jellyfin stamps a play with the instant it happened and states it in UTC, so
    the day is not the first ten characters of the string: a film finished at
    half past midnight in Paris is stamped the evening before, and reading the
    text lands it a day early. The other road the same play travels — the live
    connection, which keeps the instant and asks for the local day off it — would
    then disagree with the dump about a play both of them saw.

    A cell holding a bare day and no hour at all is taken at its word instead. A
    media server never writes one, but this document is saved out of a browser
    and reaches us through a member's hands, and reading midnight-in-UTC into a
    day nobody stated an hour for would move it west of Greenwich for nothing.
    """
    stated = value.strip() if isinstance(value, str) else ""
    try:
        return datetime.date.fromisoformat(stated)
    except ValueError:
        pass
    played_at = moment(stated)
    return timezone.localdate(played_at) if played_at is not None else None


def _ids(provider_ids) -> dict:
    """Return the catalogue numbers a row names, spelled the way this project spells them.

    Jellyfin keeps whatever capitalisation the plugin that filled the row in
    used — ``Tmdb`` from one, ``TMDB`` from another — and this catalogue is lower
    case throughout. Everything is carried across, including catalogues nothing
    here reads: an identifier costs nothing to keep, and which of them is worth
    something is the matcher's question rather than this module's.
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
    except (TypeError, ValueError):
        return None


def _later(current, other) -> datetime.date | None:
    """Keep the last day the member watched anything in this season.

    The season was finished the day its final episode was, not the day its first
    was, and the episodes arrive in whatever order the library listed them.
    """
    if other is None:
        return current
    if current is None:
        return other
    return max(current, other)
