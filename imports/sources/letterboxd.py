"""Turn a Letterboxd archive into entries, folding the files in order of what each is worth.

Title and year tell films apart: the diary and reviews link to the member's log, not the film.
"""

from __future__ import annotations

import datetime
import html
from typing import NamedTuple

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

# The files whose rows are each a viewing, linked to the member's log rather than the film's page.
# A review of a logged viewing is also its diary line.
LOGS = (REVIEWS, DIARY)

# Whose "Date" says when a film was recorded: marked seen, rated, put on the watchlist, logged.
DATED_BY = (WATCHED, RATINGS, WATCHLIST, DIARY, REVIEWS)

# Letterboxd already grades out of five, in halves.
MAX_RATING = 5.0


class Logged(NamedTuple):
    """One diary or reviews row: a viewing, and what was thought of it then."""

    day: datetime.date | None
    rating: float | None
    review: str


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
            "logs": [],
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
    if origin in LOGS:
        # Only "Watched Date" says when a film was seen: "Date" is when the row was written.
        found["logs"].append(Logged(parse_date(row.watched_date), _rating(row.rating), row.review))
    elif found["rating"] is None:
        found["rating"] = _rating(row.rating)
    found["rewatch"] = found["rewatch"] or row.rewatch
    if found["dated"].get(origin) is None:
        found["dated"][origin] = parse_date(row.date)
    link = "log" if origin in LOGS else "page"
    found[link] = found[link] or letterboxd_page(row.uri)


def _entry(found: dict) -> Entry:
    viewings = _viewings(found)
    rating = _latest(found["logs"], lambda log: log.rating is not None)
    review = _latest(found["logs"], lambda log: bool(log.review))
    return Entry(
        # The title and year it was folded on name the row, stable across re-imports.
        source_ref=_reference(found),
        kind=MOVIE,
        title=found["name"],
        year=found["year"],
        link=found["page"] or found["log"],
        recorded_on=next(filter(None, map(found["dated"].get, DATED_BY)), None),
        shelf=found["shelf"],
        # One grade per title: the most recent viewing's, else the ratings file's.
        rating=rating.rating if rating else found["rating"],
        review=review.review if review else "",
        watched_date=viewings[0][1] if viewings else None,
        rewatch=found["rewatch"],
        viewings=viewings,
        lists=tuple(found["places"]),
    )


def _viewings(found: dict) -> tuple[tuple[str, datetime.date], ...]:
    """One viewing per day the diary or reviews name, oldest first: a day holds one viewing here.

    The reference is the day, not the log's link, which changes from one export to the next.
    """
    reference = _reference(found)
    days = sorted({log.day for log in found["logs"] if log.day})
    return tuple((f"{reference}::{day.isoformat()}", day) for day in days)


def _latest(logs: list[Logged], carries) -> Logged | None:
    """The most recent log row that ``carries`` something, an undated one counting as oldest."""
    kept = [log for log in logs if carries(log)]
    if not kept:
        return None
    # ``max`` keeps the first of equals: a review before its diary line.
    return max(kept, key=lambda log: (log.day is not None, log.day or datetime.date.min))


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
