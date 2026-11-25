"""Turn a Letterboxd archive into entries, folding the files in order of what each is worth.

Title and year tell films apart: the diary and reviews link to the member's log, not the film.
"""

from __future__ import annotations

import html

from django.utils.html import strip_tags

from connectors.letterboxd_export import (
    DIARY,
    RATINGS,
    REVIEWS,
    WATCHED,
    WATCHLIST,
    LetterboxdListItem,
    LetterboxdRow,
    letterboxd_page,
    read_archive,
)
from lists.models import Visibility
from moviebuff.catalogues import MOVIE

from . import WATCHED as SHELF_WATCHED
from . import WATCHLIST as SHELF_WATCHLIST
from . import Entry, Extras, ListDraft, parse_date, refusing_archives

# Read best first and keep the first answer: a review says more than a grade, a diary line is
# dated by the member and a ratings line by the day typed.
ORDER = (REVIEWS, DIARY, RATINGS, WATCHED, WATCHLIST)

# The files whose link is the member's log of a viewing rather than the film's page.
LOGS = (REVIEWS, DIARY)

# Whose "Date" says when a film was recorded: marked seen, rated, put on the watchlist, logged.
DATED_BY = (WATCHED, RATINGS, WATCHLIST, DIARY, REVIEWS)

# Letterboxd already grades out of five, in halves.
MAX_RATING = 5.0


def read(fileobj) -> list[Entry] | None:
    """Return one entry per film the archive names, or ``None`` if it is not one."""
    with refusing_archives():
        export = read_archive(fileobj)
    if export is None:
        return None
    merged: dict[str, dict] = {}
    for origin in ORDER:
        for row in export.of(origin):
            _fold(merged, row, origin)
    # A film only on a list is still an entry.
    for listed in export.lists:
        for item in listed.items:
            found = _found(merged, item)
            found["places"].append((_list_ref(listed), item.position, _plain(item.note)))
            found["page"] = found["page"] or letterboxd_page(item.uri)
    return [_entry(found) for found in merged.values()]


def extras(fileobj) -> Extras:
    """Return the member's own lists, without the films on them."""
    with refusing_archives():
        export = read_archive(fileobj)
    if export is None:
        return Extras()
    return Extras(
        lists=[
            ListDraft(
                ref=_list_ref(listed),
                title=listed.name,
                description=_plain(listed.description),
                # The export does not say who read a list, and a public one is published to the
                # Fediverse: the member widens it, never the import.
                visibility=Visibility.PRIVATE,
            )
            for listed in export.lists
            if listed.items
        ]
    )


def _list_ref(listed) -> str:
    return listed.uri or listed.name


def _plain(text) -> str:
    """Letterboxd writes descriptions and notes in a little HTML; a list here holds text."""
    return html.unescape(strip_tags(text or "")).strip()


def _key(row: LetterboxdRow | LetterboxdListItem) -> str:
    """What counts as the same film across the files: title and year, which every file gives."""
    return f"{row.name.casefold()}␟{row.year or ''}"


def _found(merged: dict[str, dict], row: LetterboxdRow | LetterboxdListItem) -> dict:
    """What is known so far of the film this row names, started empty the first time."""
    return merged.setdefault(
        _key(row),
        {
            "name": row.name,
            "year": row.year,
            "page": "",
            "log": "",
            "dated": {},
            "shelf": "",
            "rating": None,
            "review": "",
            "watched_date": None,
            "rewatch": False,
            "places": [],
        },
    )


def _fold(merged: dict[str, dict], row: LetterboxdRow, origin: str) -> None:
    """Add what this row knows to what the film is already known to be."""
    found = _found(merged, row)
    # A film only on the watchlist is one to watch; in any other file it has been seen.
    if origin == WATCHLIST:
        found["shelf"] = found["shelf"] or SHELF_WATCHLIST
    else:
        found["shelf"] = SHELF_WATCHED
    if found["rating"] is None:
        found["rating"] = _rating(row.rating)
    if not found["review"]:
        found["review"] = row.review
    # Only the diary's "Watched Date" says when a film was seen: the "Date" column is when the row
    # was written.
    if found["watched_date"] is None:
        found["watched_date"] = parse_date(row.watched_date)
    found["rewatch"] = found["rewatch"] or row.rewatch
    if found["dated"].get(origin) is None:
        found["dated"][origin] = parse_date(row.date)
    link = "log" if origin in LOGS else "page"
    found[link] = found[link] or letterboxd_page(row.uri)


def _entry(found: dict) -> Entry:
    return Entry(
        # The title and year it was folded on name the row, stable across re-imports.
        source_ref=_reference(found),
        kind=MOVIE,
        title=found["name"],
        year=found["year"],
        link=found["page"] or found["log"],
        recorded_on=next(filter(None, map(found["dated"].get, DATED_BY)), None),
        shelf=found["shelf"],
        rating=found["rating"],
        review=found["review"],
        watched_date=found["watched_date"],
        rewatch=found["rewatch"],
        lists=tuple(found["places"]),
    )


def _reference(found) -> str:
    return f"{found['name'].casefold()}::{found['year'] or ''}"


def _rating(value) -> float | None:
    """Read a Letterboxd grade, which is already out of five."""
    try:
        rating = float(value)
    except (TypeError, ValueError):
        return None
    if not 0 < rating <= MAX_RATING:
        return None
    return rating
