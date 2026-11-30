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

from connectors.archives import check
from connectors.pages import on_hosts, page_on

# Read order is worth order: a viewing dated by the member outranks one dated at entry, and a
# review outranks a bare grade; the caller keeps the first answer.
DIARY = "diary"
REVIEWS = "reviews"
RATINGS = "ratings"
WATCHED = "watched"
WATCHLIST = "watchlist"

# The ``deleted/`` and ``orphaned/`` copies are absent: importing them would restore what the
# member removed. Lists are one file each under ``LISTS_DIR``, never ``deleted/lists/``.
FILES = {
    DIARY: "diary.csv",
    REVIEWS: "reviews.csv",
    RATINGS: "ratings.csv",
    WATCHED: "watched.csv",
    WATCHLIST: "watchlist.csv",
}
LISTS_DIR = "lists/"

# Cap what comes out of the zip.
MAX_UNCOMPRESSED_BYTES = 64 * 1024 * 1024

# Letterboxd writes "Yes" and leaves the cell empty otherwise.
YES = "yes"

# A link back into Letterboxd names a page the member is leaving: its words stay, not its address.
LETTERBOXD_HOSTS = ("letterboxd.com", "boxd.it")


@dataclass(frozen=True)
class LetterboxdRow:
    """One line of one file, in the terms every file spells alike."""

    origin: str
    name: str
    year: int | None
    # A ``boxd.it`` link: the film's page, or in the diary and reviews the member's log.
    uri: str
    # The day the row was written: seen, rated or added, by file.
    date: str = ""
    watched_date: str = ""
    rating: str = ""
    review: str = ""
    rewatch: bool = False
    tags: tuple[str, ...] = field(default_factory=tuple)


@dataclass(frozen=True)
class LetterboxdListItem:
    """One film on one of the member's lists, at its place there, with their note on it."""

    position: int
    name: str
    year: int | None
    uri: str
    note: str = ""


@dataclass(frozen=True)
class LetterboxdList:
    """One of the member's own lists; ``uri`` is its ``boxd.it`` link, stable across exports."""

    name: str
    uri: str
    description: str = ""
    items: tuple[LetterboxdListItem, ...] = ()


class LetterboxdExport:
    """The rows of one archive, grouped by the file each came from, and its lists."""

    def __init__(
        self, rows: dict[str, list[LetterboxdRow]], lists: list[LetterboxdList] | None = None
    ):
        self.rows = rows
        self.lists = lists or []

    def of(self, origin: str) -> list[LetterboxdRow]:
        return self.rows.get(origin, [])

    def __bool__(self) -> bool:
        return any(self.rows.values()) or bool(self.lists)


def read_archive(fileobj) -> LetterboxdExport | None:
    """Return the rows of a Letterboxd zip, or ``None`` if it is not one (wrong download).

    Raises :class:`~connectors.archives.Encrypted` and :class:`~connectors.archives.TooLarge`.
    """
    try:
        with zipfile.ZipFile(fileobj) as archive:
            check(archive.infolist(), MAX_UNCOMPRESSED_BYTES)
            found = {origin: _read_member(archive, name, origin) for origin, name in FILES.items()}
            lists = [
                read
                for name in archive.namelist()
                if name.startswith(LISTS_DIR) and name.endswith(".csv")
                if (read := _read_list(archive.read(name))) is not None
            ]
    # RuntimeError: a member compressed in a way zipfile cannot read.
    except (zipfile.BadZipFile, OSError, ValueError, RuntimeError):
        return None
    rows = {origin: got for origin, got in found.items() if got is not None}
    return LetterboxdExport(rows, lists) if rows or lists else None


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


def _read_list(raw: bytes) -> LetterboxdList | None:
    """Return one list file's list, or ``None`` if it is not laid out as one."""
    text = io.StringIO(raw.decode("utf-8-sig", errors="replace"), newline="")
    # One CSV for the whole file: a description may hold blank lines inside its quotes.
    records = [record for record in csv.reader(text) if any(cell.strip() for cell in record)]
    if len(records) < 3:
        return None
    about = dict(zip(records[1], records[2], strict=False))
    if "Name" not in about:
        return None
    films = records[3:]
    header = films[0] if films else []
    items = tuple(
        _list_item(dict(zip(header, record, strict=False)), place)
        for place, record in enumerate(films[1:], start=1)
    )
    return LetterboxdList(
        name=(about.get("Name") or "").strip(),
        uri=(about.get("URL") or "").strip(),
        description=(about.get("Description") or "").strip(),
        items=tuple(item for item in items if item.name),
    )


def _list_item(entry, place) -> LetterboxdListItem:
    return LetterboxdListItem(
        position=_integer(entry.get("Position")) or place,
        name=(entry.get("Name") or "").strip(),
        year=_integer(entry.get("Year")),
        uri=(entry.get("URL") or "").strip(),
        note=(entry.get("Description") or "").strip(),
    )


def _names_a_film(entry) -> bool:
    return bool((entry.get("Name") or "").strip())


def _row(entry, origin) -> LetterboxdRow:
    return LetterboxdRow(
        origin=origin,
        name=(entry.get("Name") or "").strip(),
        year=_integer(entry.get("Year")),
        uri=(entry.get("Letterboxd URI") or "").strip(),
        date=(entry.get("Date") or "").strip(),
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
    return not on_hosts(host, LETTERBOXD_HOSTS)


def letterboxd_page(url: str) -> str:
    """Return ``url`` if it is an ``https`` page on Letterboxd, else ``""``."""
    return page_on(url, LETTERBOXD_HOSTS)


def _integer(value) -> int | None:
    try:
        return int((value or "").strip())
    except (TypeError, ValueError):
        return None


def _tags(value) -> tuple[str, ...]:
    return tuple(tag.strip() for tag in (value or "").split(",") if tag.strip())
