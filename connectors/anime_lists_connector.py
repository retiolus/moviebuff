"""The anime id mapping the Fribb/anime-lists project publishes.

Not a service with an API: a JSON file served out of a repository, joining two
other projects' lists — manami-project's offline database, which holds the
MyAnimeList/AniList/Kitsu/AniDB cluster, and the Anime-Lists project's long
running AniDB-to-TheTVDB pairing, which is where the season numbers come from.
The join is on AniDB's id, so an anime absent from AniDB is absent here even when
MyAnimeList numbers it, and the coverage is partial by construction.

Read into a backfill and never on a request. What it asserts is written into this
server's own tables, so the file is a source rather than a dependency: if it
stops being published tomorrow, everything already read from it stays.

Two irregularities in the file decide most of what is below. A film's TMDB id
comes as a list and sometimes holds several, which names no single film and is
dropped. And a series is named by one entry *per season* — 1237 of the 4259
series it covers are named more than once — so an id from here binds to the
season it describes, not to the series, unless the series is named just once.
"""

from __future__ import annotations

import json
from collections import Counter
from dataclasses import dataclass, field

import requests

from moviebuff.catalogues import MOVIE, TV

URL = "https://raw.githubusercontent.com/Fribb/anime-lists/master/anime-list-full.json"

# The file is some 7.5 MB and grows; the cap is what stops the far side deciding
# how much memory this costs, not a guess at the current size.
MAX_BYTES = 32 * 1024 * 1024
CONNECT_TIMEOUT = 5
READ_TIMEOUT = 60

# What the file calls each catalogue, and what this project calls it. AniDB is
# the pivot the whole file is joined on, and is carried like any other id.
CLUSTER = {
    "mal_id": "mal",
    "anidb_id": "anidb",
    "anilist_id": "anilist",
    "kitsu_id": "kitsu",
}

# A series has two more that a film does not: TheTVDB numbers no film, and IMDb
# is a canonical anchor on a film's own row, where this table has no business.
TV_ONLY = {"tvdb_id": "tvdb", "imdb_id": "imdb"}


@dataclass(frozen=True)
class AnimeMapping:
    """One pairing the file asserts: a title, and the ids it is known by.

    ``season_number`` is the season an entry describes, and ``None`` means the
    entry describes the whole series — which is only ever said of a series the
    file names exactly once.

    ``episode_offset`` is where the entry starts inside that season: an anime
    numbering its own episodes from one, laid over a season that had run for
    ``episode_offset`` episodes already. It is what tells two entries sharing a
    season apart — 397 pairs of series and season are named more than once — and
    the file gives it for 511 entries out of 7084.
    """

    kind: str
    tmdb_id: int
    ids: dict = field(default_factory=dict)
    season_number: int | None = None
    episode_offset: int = 0


class AnimeListsConnector:
    """Read the mapping, from the project's repository or from a copy on disk."""

    def __init__(self, url: str = URL):
        self.url = url

    def fetch(self) -> list[dict] | None:
        """Return the file's entries, or ``None`` if it could not be read.

        Bounded the way the rating clients are — one host, no redirects, a capped
        body — but with room and patience for a file rather than a few kilobytes.
        """
        try:
            with requests.get(
                self.url,
                timeout=(CONNECT_TIMEOUT, READ_TIMEOUT),
                stream=True,
                allow_redirects=False,
            ) as response:
                if response.status_code != 200:
                    return None
                body = response.raw.read(MAX_BYTES + 1, decode_content=True)
                if len(body) > MAX_BYTES:
                    return None
            return _entries(json.loads(body))
        except (requests.RequestException, ValueError):
            return None

    def read(self, path) -> list[dict] | None:
        """Return the entries of a copy already downloaded, or ``None``."""
        try:
            with open(path, "rb") as handle:
                return _entries(json.load(handle))
        except (OSError, ValueError):
            return None


def _entries(payload):
    return payload if isinstance(payload, list) else None


def mappings_in(entries) -> list[AnimeMapping]:
    """Turn the file's entries into the pairings this server can act on.

    Everything ambiguous is dropped rather than guessed at. An entry naming
    several films names no film; an entry carrying no id beyond the TMDB one it
    is joined on says nothing; and a series named by several entries has each of
    them pinned to its own season, since that is what each entry is about.
    """
    entries = [entry for entry in entries or [] if isinstance(entry, dict)]
    named_once = _series_named_once(entries)
    mappings = []
    for entry in entries:
        mapping = _mapping_of(entry, named_once)
        if mapping is not None:
            mappings.append(mapping)
    return mappings


def _series_named_once(entries) -> set:
    """Return the TMDB series ids the file names exactly once.

    Those are the entries that describe a whole series rather than a season of
    one, and the only ones whose ids may be filed against the series itself.
    """
    counted = Counter()
    for entry in entries:
        tmdb_id = _tv_id(entry)
        if tmdb_id is not None:
            counted[tmdb_id] += 1
    return {tmdb_id for tmdb_id, count in counted.items() if count == 1}


def _mapping_of(entry, named_once):
    tv_id = _tv_id(entry)
    if tv_id is not None:
        ids = _ids_of(entry, TV)
        if not ids:
            return None
        if tv_id in named_once:
            return AnimeMapping(kind=TV, tmdb_id=tv_id, ids=ids)
        season = (entry.get("season") or {}).get("tmdb")
        if not isinstance(season, int):
            # One of several entries for the series, and nothing says which part
            # of it this one is. Filing it against the series would say the whole
            # series is what MyAnimeList numbers here, which it is not.
            return None
        return AnimeMapping(
            kind=TV,
            tmdb_id=tv_id,
            ids=ids,
            season_number=season,
            episode_offset=_offset(entry),
        )

    movie_id = _movie_id(entry)
    if movie_id is None:
        return None
    ids = _ids_of(entry, MOVIE)
    return AnimeMapping(kind=MOVIE, tmdb_id=movie_id, ids=ids) if ids else None


def _offset(entry) -> int:
    """Return how far into the season an entry starts, zero when it starts at one."""
    offset = (entry.get("episode_offset") or {}).get("tmdb")
    return offset if isinstance(offset, int) else 0


def _tv_id(entry):
    tmdb = entry.get("themoviedb_id")
    value = tmdb.get("tv") if isinstance(tmdb, dict) else None
    return value if isinstance(value, int) else None


def _movie_id(entry):
    """Return the one TMDB film an entry names, or ``None`` if it names none or several."""
    tmdb = entry.get("themoviedb_id")
    values = tmdb.get("movie") if isinstance(tmdb, dict) else None
    if not isinstance(values, list) or len(values) != 1:
        return None
    return values[0] if isinstance(values[0], int) else None


def _ids_of(entry, kind) -> dict:
    """Return the catalogue ids an entry carries, as provider to value."""
    ids = {}
    fields = dict(CLUSTER, **TV_ONLY) if kind == TV else CLUSTER
    for key, provider in fields.items():
        value = _single(entry.get(key))
        if value is not None:
            ids[provider] = str(value)
    return ids


def _single(value):
    """Return the one value a field holds, or ``None`` when it holds none or several.

    IMDb arrives as a list, and a handful of entries carry several — one anime
    released as more than one title. Which of them is *the* id has no answer, so
    the entry keeps none.
    """
    if isinstance(value, list):
        return value[0] if len(value) == 1 else None
    return value if isinstance(value, (int, str)) and value != "" else None
