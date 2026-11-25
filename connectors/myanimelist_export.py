"""Read the XML export a MyAnimeList member downloads, gzipped or not.

Films and series share one numbering, so an entry says what it is (``series_type``).
"""

from __future__ import annotations

import gzip
import io
import zlib
from dataclasses import dataclass
from xml.etree import ElementTree

# The whole document is parsed at once: cap what is read, not what the sender claims.
MAX_BYTES = 32 * 1024 * 1024

# MyAnimeList's own word for a date it does not have.
NO_DATE = "0000-00-00"

# Anything that is not a film is watched an episode at a time: a series, an OVA of one episode
# included.
MOVIE_TYPES = frozenset({"Movie"})

# ``On-Hold`` has no shelf: the member neither dropped it nor is watching it.
STATUS = {
    "Completed": "watched",
    "Watching": "watching",
    "Dropped": "dropped",
    "Plan to Watch": "watchlist",
    "On-Hold": "",
}


@dataclass(frozen=True)
class MyAnimeListEntry:
    """One title on a member's list, with what they recorded about it."""

    mal_id: int
    title: str
    kind: str
    series_episodes: int
    watched_episodes: int
    score: int
    status: str
    start_date: str = ""
    finish_date: str = ""
    times_watched: int = 0
    comments: str = ""
    tags: tuple[str, ...] = ()

    @property
    def is_movie(self) -> bool:
        return self.kind in MOVIE_TYPES

    @property
    def shelf(self) -> str:
        """The standing this project would put the title on, or ``""``."""
        return STATUS.get(self.status, "")


def read_export(fileobj) -> list[MyAnimeListEntry] | None:
    """Return the entries of a MyAnimeList export, or ``None`` if it is not one.

    Gzip is sniffed, not trusted to the file name: a browser may have decompressed it.
    """
    try:
        body = fileobj.read(MAX_BYTES + 1)
    except OSError:
        return None
    if len(body) > MAX_BYTES:
        return None
    body = _decompressed(body)
    if body is None:
        return None
    try:
        root = ElementTree.fromstring(body)
    except ElementTree.ParseError:
        return None
    if root.tag != "myanimelist":
        return None
    return [entry for entry in map(_entry, root.findall("anime")) if entry is not None]


def _decompressed(body):
    """Return the document, whether or not it arrived gzipped, or ``None`` past the cap."""
    if not body.startswith(b"\x1f\x8b"):
        return body
    try:
        document = gzip.GzipFile(fileobj=io.BytesIO(body)).read(MAX_BYTES + 1)
    except (OSError, EOFError, zlib.error):
        return None
    return document if len(document) <= MAX_BYTES else None


def _entry(node) -> MyAnimeListEntry | None:
    mal_id = _number(node, "series_animedb_id")
    if not mal_id:
        # Only this number reaches the catalogue; a title alone would be a guess.
        return None
    return MyAnimeListEntry(
        mal_id=mal_id,
        title=_text(node, "series_title"),
        kind=_text(node, "series_type"),
        series_episodes=_number(node, "series_episodes"),
        watched_episodes=_number(node, "my_watched_episodes"),
        score=_number(node, "my_score"),
        status=_text(node, "my_status"),
        start_date=_date(node, "my_start_date"),
        finish_date=_date(node, "my_finish_date"),
        times_watched=_number(node, "my_times_watched"),
        comments=_text(node, "my_comments"),
        tags=_tags(_text(node, "my_tags")),
    )


def _text(node, tag) -> str:
    found = node.find(tag)
    return (found.text or "").strip() if found is not None else ""


def _number(node, tag) -> int:
    try:
        return int(_text(node, tag))
    except ValueError:
        return 0


def _date(node, tag) -> str:
    value = _text(node, tag)
    return "" if value == NO_DATE else value


def _tags(value) -> tuple[str, ...]:
    return tuple(tag.strip() for tag in value.split(",") if tag.strip())
