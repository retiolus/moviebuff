"""Read the export archive Letterboxd hands a member.

Not an API client: Letterboxd has no public one. What a member can get is a zip
of CSV files, downloaded from their own settings page, and this reads it.

The archive holds one file per thing Letterboxd records, and the same film shows
up in several of them — a graded viewing is a row in ``diary.csv``, another in
``ratings.csv`` and another in ``watched.csv``. Which file a fact comes from is
what says how much it is worth, so each row is kept with the file that carried
it and the merging is left to the caller.

Nothing here knows what a film is. It reads rows, and the ``imports`` app turns
them into something this catalogue can act on.
"""

from __future__ import annotations

import csv
import io
import zipfile
from dataclasses import dataclass, field

# The files this reader takes something from, and what each one is worth. A
# viewing dated by the member outranks one dated by the day it was typed in, and
# a review outranks a bare grade of the same film, so they are read in this order
# and the caller keeps the first answer it gets.
DIARY = "diary"
REVIEWS = "reviews"
RATINGS = "ratings"
WATCHED = "watched"
WATCHLIST = "watchlist"

# Where each lives inside the archive. The ``deleted/`` and ``orphaned/`` copies
# are deliberately absent: they hold what the member removed or what Letterboxd
# could no longer place, and importing either would put back something taken out.
FILES = {
    DIARY: "diary.csv",
    REVIEWS: "reviews.csv",
    RATINGS: "ratings.csv",
    WATCHED: "watched.csv",
    WATCHLIST: "watchlist.csv",
}

# A zip is a compressed archive somebody uploaded, so the cap is on what comes
# out of it rather than on what went in — the ratio between the two is the whole
# trick of a decompression bomb.
MAX_UNCOMPRESSED_BYTES = 64 * 1024 * 1024

# Letterboxd writes "Yes" and leaves the cell empty otherwise.
YES = "yes"


@dataclass(frozen=True)
class LetterboxdRow:
    """One line of one file, in the terms every file spells alike.

    ``uri`` is the film's address on Letterboxd — a ``boxd.it`` short link, which
    names the member's own log of the film rather than the film itself, so it is
    kept for provenance and never read as an identifier.
    """

    origin: str
    name: str
    year: int | None
    uri: str
    date: str = ""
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
    """Return the rows of a Letterboxd zip, or ``None`` if it is not one.

    A file that is not a zip, or a zip holding none of the files this knows, is
    not an export — the member picked the wrong download, and saying so is worth
    more than importing nothing without a word.
    """
    try:
        with zipfile.ZipFile(fileobj) as archive:
            if _uncompressed_size(archive) > MAX_UNCOMPRESSED_BYTES:
                return None
            found = {
                origin: _read_member(archive, name, origin)
                for origin, name in FILES.items()
            }
    except (zipfile.BadZipFile, OSError, ValueError):
        return None
    rows = {origin: got for origin, got in found.items() if got is not None}
    return LetterboxdExport(rows) if rows else None


def _uncompressed_size(archive) -> int:
    return sum(info.file_size for info in archive.infolist())


def _read_member(archive, name, origin) -> list[LetterboxdRow] | None:
    """Return one file's rows, or ``None`` when the archive does not hold it.

    An older export is missing files a newer one has, and a member who never
    reviewed anything gets no ``reviews.csv`` at all, so absence is normal and
    never an error.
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
        date=(entry.get("Date") or "").strip(),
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
