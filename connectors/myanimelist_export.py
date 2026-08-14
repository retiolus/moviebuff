"""Read the export file MyAnimeList hands a member.

Not an API client either: what a member can download from their own list page is
a gzipped XML document, and this reads it — gzipped or not, since a browser that
decompresses on the way in leaves the plain file behind.

MyAnimeList numbers a film and a series in one sequence and calls both an anime,
which is why an entry says what it is (``series_type``) rather than being filed
under a kind. Turning that number into a title this catalogue holds is the
``imports`` app's job, through the correspondence table the anime backfill
already reads.
"""

from __future__ import annotations

import gzip
from dataclasses import dataclass
from xml.etree import ElementTree

# The whole document is parsed at once, so the cap is on what is read rather
# than on what the sender claimed to be sending.
MAX_BYTES = 32 * 1024 * 1024

# MyAnimeList's own word for a date it does not have.
NO_DATE = "0000-00-00"

# What an entry says it is. Everything that is not a film is watched an episode
# at a time, which is what this catalogue calls a series — an OVA of one episode
# included, since MyAnimeList still numbers its episodes.
MOVIE_TYPES = frozenset({"Movie"})

# The standings a list can put a title in, and what this project calls each.
# ``On-Hold`` has no shelf here: a member who stopped for now has neither dropped
# it nor is watching it, and the honest answer is the one they set themselves.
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

    Gzip is sniffed rather than trusted to a file name: the same document is
    served compressed and, once a browser has been through it, not.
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
    """Return the document, whether or not it arrived gzipped."""
    if not body.startswith(b"\x1f\x8b"):
        return body
    try:
        return gzip.decompress(body)
    except (OSError, EOFError):
        return None


def _entry(node) -> MyAnimeListEntry | None:
    mal_id = _number(node, "series_animedb_id")
    if not mal_id:
        # Nothing else in the entry can name the title on its own: the catalogue
        # is reached through this number, and a title alone would be a guess.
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
