"""Read the zip of Settings › Data › Raw Export, Trakt's only export open to every member.

An endpoint may be paged (``name-1.json``…); an ``_errors.json`` means something is missing.
"""

from __future__ import annotations

import json
import zipfile
from dataclasses import dataclass, field

from connectors.archives import check

HISTORY = "watched-history"
RATINGS_MOVIES = "ratings-movies"
RATINGS_SHOWS = "ratings-shows"
RATINGS_SEASONS = "ratings-seasons"
RATINGS_EPISODES = "ratings-episodes"
COMMENTS_MOVIES = "comments-movies"
COMMENTS_SHOWS = "comments-shows"
COMMENTS_SEASONS = "comments-seasons"
WATCHLIST = "lists-watchlist"
HIDDEN = "hidden-progress-watched"
LISTS = "lists-lists"

FILES = (
    HISTORY,
    RATINGS_MOVIES,
    RATINGS_SHOWS,
    RATINGS_SEASONS,
    RATINGS_EPISODES,
    COMMENTS_MOVIES,
    COMMENTS_SHOWS,
    COMMENTS_SEASONS,
    WATCHLIST,
    HIDDEN,
    LISTS,
)

ERRORS = "_errors.json"

# Cap what comes out of the zip: it is parsed in the upload request, at about six times its size
# in memory. Eleven thousand viewings are seven megabytes.
MAX_UNCOMPRESSED_BYTES = 64 * 1024 * 1024


@dataclass(frozen=True)
class TraktExport:
    """The records of one archive, by endpoint; ``list_items`` by a list's ``ids.trakt``."""

    records: dict[str, list[dict]]
    list_items: dict[int, list[dict]] = field(default_factory=dict)
    partial: bool = False

    def of(self, name: str) -> list[dict]:
        return self.records.get(name, [])


def read_archive(fileobj, names=FILES) -> TraktExport | None:
    """Return what a Trakt zip holds, or ``None`` if it holds none of the files read here.

    Raises :class:`~connectors.archives.Encrypted` and :class:`~connectors.archives.TooLarge`.
    """
    try:
        with zipfile.ZipFile(fileobj) as archive:
            members = _members(archive)
            if not any(_pages(members, name) for name in FILES):
                return None
            pages = {name: _pages(members, name) for name in names}
            check(_wanted(members, pages), MAX_UNCOMPRESSED_BYTES)
            records = {name: _read(archive, found) for name, found in pages.items() if found}
            list_items = _list_items(archive, members, records.get(LISTS, []))
            partial = ERRORS in members
    # RuntimeError: unsupported compression, JSON nested too deep.
    except (zipfile.BadZipFile, OSError, ValueError, RuntimeError):
        return None
    return TraktExport(records=records, list_items=list_items, partial=partial)


def _members(archive) -> dict[str, zipfile.ZipInfo]:
    """Index the archive's files by their own name, whatever folder they sit in."""
    found = {}
    for info in archive.infolist():
        if info.is_dir():
            continue
        found.setdefault(info.filename.rsplit("/", 1)[-1], info)
    return found


def _pages(members, base) -> list[zipfile.ZipInfo]:
    """Return the files one endpoint was written to, first page first."""
    if f"{base}.json" in members:
        return [members[f"{base}.json"]]
    found = []
    # Looked up by name, not split off a number: a list's slug may end in one.
    while f"{base}-{len(found) + 1}.json" in members:
        found.append(members[f"{base}-{len(found) + 1}.json"])
    return found


def _wanted(members, pages):
    yield from (info for found in pages.values() for info in found)
    yield from (info for name, info in members.items() if name.startswith("lists-list-"))


def _read(archive, pages) -> list[dict]:
    """Return the records of every page as one list; a page that is not a JSON array is skipped."""
    records = []
    for info in pages:
        try:
            payload = json.loads(archive.read(info).decode("utf-8-sig"))
        except (ValueError, RecursionError):
            continue
        if isinstance(payload, list):
            records.extend(entry for entry in payload if isinstance(entry, dict))
    return records


def _list_items(archive, members, lists) -> dict[int, list[dict]]:
    """Return what each of the member's own lists holds, keyed by the list's number."""
    items = {}
    for row in lists:
        ids = row.get("ids")
        if not isinstance(ids, dict):
            continue
        number, slug = ids.get("trakt"), ids.get("slug")
        if not isinstance(number, int) or not isinstance(slug, str) or not slug:
            continue
        found = _pages(members, f"lists-list-{number}-{slug}")
        if found:
            items[number] = _read(archive, found)
    return items
