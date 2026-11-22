"""Read the export zip a Letterboxd member downloads (there is no public API).

The same film appears in several CSV files: each row keeps its file and the caller merges.
"""

from __future__ import annotations

import csv
import html
import io
import re
import zipfile
from dataclasses import dataclass, field
from urllib.parse import urlsplit

# Read order is worth order: a viewing dated by the member outranks one dated at entry, and a
# review outranks a bare grade; the caller keeps the first answer.
DIARY = "diary"
REVIEWS = "reviews"
RATINGS = "ratings"
WATCHED = "watched"
WATCHLIST = "watchlist"

# The ``deleted/`` and ``orphaned/`` copies are absent: importing them would restore what the
# member removed.
FILES = {
    DIARY: "diary.csv",
    REVIEWS: "reviews.csv",
    RATINGS: "ratings.csv",
    WATCHED: "watched.csv",
    WATCHLIST: "watchlist.csv",
}

# Cap what comes out of the zip, not what went in: decompression bombs hide in the ratio.
MAX_UNCOMPRESSED_BYTES = 64 * 1024 * 1024

# Letterboxd writes "Yes" and leaves the cell empty otherwise.
YES = "yes"

# A link back into Letterboxd names a page the member is leaving: its words stay, not its address.
LETTERBOXD_HOSTS = ("letterboxd.com", "boxd.it")


@dataclass(frozen=True)
class LetterboxdRow:
    """One line of one file, in the terms every file spells alike.

    ``uri`` is a ``boxd.it`` link to the member's own log: provenance, never an identifier.
    """

    origin: str
    name: str
    year: int | None
    uri: str
    watched_date: str = ""
    rating: str = ""
    review: str = ""
    rewatch: bool = False
    tags: tuple[str, ...] = field(default_factory=tuple)


class LetterboxdExport:
    """The rows of one archive, grouped by the file each came from."""

    def __init__(self, rows: dict[str, list[LetterboxdRow]]):
        self.rows = rows

    def of(self, origin: str) -> list[LetterboxdRow]:
        return self.rows.get(origin, [])

    def __bool__(self) -> bool:
        return any(self.rows.values())


def read_archive(fileobj) -> LetterboxdExport | None:
    """Return the rows of a Letterboxd zip, or ``None`` if it is not one (wrong download)."""
    try:
        with zipfile.ZipFile(fileobj) as archive:
            if _uncompressed_size(archive) > MAX_UNCOMPRESSED_BYTES:
                return None
            found = {origin: _read_member(archive, name, origin) for origin, name in FILES.items()}
    except (zipfile.BadZipFile, OSError, ValueError):
        return None
    rows = {origin: got for origin, got in found.items() if got is not None}
    return LetterboxdExport(rows) if rows else None


def _uncompressed_size(archive) -> int:
    return sum(info.file_size for info in archive.infolist())


def _read_member(archive, name, origin) -> list[LetterboxdRow] | None:
    """Return one file's rows, or ``None`` when the archive lacks it: older exports and members
    with no reviews lack files.
    """
    try:
        raw = archive.read(name)
    except KeyError:
        return None
    text = io.StringIO(raw.decode("utf-8-sig", errors="replace"), newline="")
    return [_row(entry, origin) for entry in csv.DictReader(text) if _names_a_film(entry)]


def _names_a_film(entry) -> bool:
    return bool((entry.get("Name") or "").strip())


def _row(entry, origin) -> LetterboxdRow:
    return LetterboxdRow(
        origin=origin,
        name=(entry.get("Name") or "").strip(),
        year=_year(entry.get("Year")),
        uri=(entry.get("Letterboxd URI") or "").strip(),
        watched_date=(entry.get("Watched Date") or "").strip(),
        rating=(entry.get("Rating") or "").strip(),
        review=plain_text(entry.get("Review") or ""),
        rewatch=(entry.get("Rewatch") or "").strip().lower() == YES,
        tags=_tags(entry.get("Tags")),
    )


def plain_text(review: str) -> str:
    """Return a review as the plain text it reads as: Letterboxd exports it in HTML.

    Only the tags Letterboxd writes come off: a ``<`` of the member's own words stays.
    """
    text = _LINK.sub(_link_as_text, review[:MAX_REVIEW_MARKUP])
    text = _BREAK.sub("\n", text)
    text = _BLOCK.sub("\n\n", text)
    text = _ENTITY.sub(lambda entity: html.unescape(entity[0]), _INLINE.sub("", text))
    text = _LINE_EDGES.sub("\n", text.replace("\r\n", "\n").replace("\r", "\n"))
    return _PARAGRAPHS.sub("\n\n", text).strip()


# Read up to here: far more than the 10,000 characters kept, and a bound on the link pattern's work.
MAX_REVIEW_MARKUP = 40_000

_LINK = re.compile(
    r"""<a\b[^<>]*?\bhref\s*=\s*("[^"<>]*"|'[^'<>]*'|[^\s<>"']+)[^<>]*>(.{0,1000}?)</a\s*>""",
    re.I | re.S,
)
_BREAK = re.compile(r"<br\s*/?>", re.I)
_BLOCK = re.compile(r"</?(?:p|blockquote)\b[^<>]*>", re.I)
_INLINE = re.compile(r"</?(?:a|b|i|u|s|em|strong|sup|sub|span|del|strike)\b[^<>]*>", re.I)
_ENTITY = re.compile(r"&(?:#\d+|#x[0-9a-f]+|amp|lt|gt|quot|apos|nbsp);", re.I)
_LINE_EDGES = re.compile(r"[ \t]*\n[ \t]*")
_PARAGRAPHS = re.compile(r"\n{3,}")


def _link_as_text(link: re.Match) -> str:
    """A link's words, and its address beside them when it leads out of Letterboxd."""
    href = html.unescape(link[1].strip("\"'"))
    if href.startswith("//"):
        href = f"https:{href}"
    words = _INLINE.sub("", link[2])
    return f"{words} ({href})" if _shown(href) and href not in words else words


def _shown(href: str) -> bool:
    try:
        parts = urlsplit(href)
    except ValueError:
        return False
    host = (parts.hostname or "").removeprefix("www.")
    if parts.scheme not in ("http", "https") or not host:
        return False
    return not any(host == own or host.endswith(f".{own}") for own in LETTERBOXD_HOSTS)


def _year(value) -> int | None:
    try:
        return int((value or "").strip())
    except (TypeError, ValueError):
        return None


def _tags(value) -> tuple[str, ...]:
    return tuple(tag.strip() for tag in (value or "").split(",") if tag.strip())
