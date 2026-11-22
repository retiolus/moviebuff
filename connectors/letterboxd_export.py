"""Read the export zip a Letterboxd member downloads (there is no public API).

The same film appears in several CSV files: each row keeps its file and the caller merges.
"""

from __future__ import annotations

import csv
import io
import zipfile
from dataclasses import dataclass, field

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
        review=(entry.get("Review") or "").strip(),
        rewatch=(entry.get("Rewatch") or "").strip().lower() == YES,
        tags=_tags(entry.get("Tags")),
    )


def _year(value) -> int | None:
    try:
        return int((value or "").strip())
    except (TypeError, ValueError):
        return None


def _tags(value) -> tuple[str, ...]:
    return tuple(tag.strip() for tag in (value or "").split(",") if tag.strip())
