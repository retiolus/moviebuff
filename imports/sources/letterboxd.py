"""Turn a Letterboxd archive into entries, folding the files in order of what each is worth.

The export has no readable identifier (``boxd.it`` names the member's log): title and year only.
The member's own lists are folded onto the same films: a film only on a list is still an entry.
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
    read_archive,
)
from lists.models import Visibility
from moviebuff.catalogues import MOVIE

from . import WATCHED as SHELF_WATCHED
from . import WATCHLIST as SHELF_WATCHLIST
from . import Entry, Extras, ListDraft, parse_date

# Read best first and keep the first answer: a review says more than a grade, a diary line is
# dated by the member and a ratings line by the day typed.
ORDER = (REVIEWS, DIARY, RATINGS, WATCHED, WATCHLIST)

# Letterboxd already grades out of five, in halves.
MAX_RATING = 5.0


def read(fileobj) -> list[Entry] | None:
    """Return one entry per film the archive names, or ``None`` if it is not one."""
    export = read_archive(fileobj)
    if export is None:
        return None
    merged: dict[str, dict] = {}
    for origin in ORDER:
        for row in export.of(origin):
            _fold(merged, row, origin)
    for listed in export.lists:
        for item in listed.items:
            _found(merged, item)["places"].append(
                (_list_ref(listed), item.position, _plain(item.note))
            )
    return [_entry(found) for found in merged.values()]


def extras(fileobj) -> Extras:
    """Return the member's own lists, without the films on them."""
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


def _key(row) -> str:
    """What counts as the same film across the files: title and year, since each file gives its
    own row's address.
    """
    return f"{row.name.casefold()}␟{row.year or ''}"


def _found(merged, row) -> dict:
    """What is known so far of the film this row names, started empty the first time."""
    return merged.setdefault(
        _key(row),
        {
            "name": row.name,
            "year": row.year,
            "uri": row.uri,
            "shelf": "",
            "rating": None,
            "review": "",
            "watched_date": None,
            "rewatch": False,
            "places": [],
        },
    )


def _fold(merged, row, origin):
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


def _entry(found) -> Entry:
    return Entry(
        # The film's own address is not in the export: the title and year it was folded on name
        # the row, stable across re-imports.
        source_ref=_reference(found),
        kind=MOVIE,
        title=found["name"],
        year=found["year"],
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
