"""The Fribb/anime-lists id mapping (AniDB to TheTVDB), read by a backfill, never on a request.

A series has one entry *per season*, so its ids bind to the season.
"""

from __future__ import annotations

import json
from collections import Counter
from dataclasses import dataclass, field

import requests

from moviebuff.catalogues import MOVIE, TV

URL = "https://raw.githubusercontent.com/Fribb/anime-lists/master/anime-list-full.json"

# The cap stops the far side deciding our memory use; the file is ~7.5 MB and grows.
MAX_BYTES = 32 * 1024 * 1024
CONNECT_TIMEOUT = 5
READ_TIMEOUT = 60

# AniDB is the pivot the file is joined on, and is carried like any other id.
CLUSTER = {
    "mal_id": "mal",
    "anidb_id": "anidb",
    "anilist_id": "anilist",
    "kitsu_id": "kitsu",
}

# TheTVDB numbers no film, and IMDb is the canonical anchor of a film's own row, not this table's.
TV_ONLY = {"tvdb_id": "tvdb", "imdb_id": "imdb"}


@dataclass(frozen=True)
class AnimeMapping:
    """One pairing the file asserts: a title and its ids.

    ``season_number`` is ``None`` for a series named once.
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
        """Return the file's entries, or ``None``: one host, no redirects, a capped body, with
        room for a large file.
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
    """Turn the file's entries into pairings, dropping the ambiguous: several films name none."""
    entries = [entry for entry in entries or [] if isinstance(entry, dict)]
    named_once = _series_named_once(entries)
    mappings = []
    for entry in entries:
        mapping = _mapping_of(entry, named_once)
        if mapping is not None:
            mappings.append(mapping)
    return mappings


def _series_named_once(entries) -> set:
    """Return the TMDB series ids the file names once: only those describe a whole series."""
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
            # One of several entries for the series: filing it against the series would claim the
            # whole series.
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

    IMDb arrives as a list; with several, no id is *the* id.
    """
    if isinstance(value, list):
        return value[0] if len(value) == 1 else None
    return value if isinstance(value, (int, str)) and value != "" else None
