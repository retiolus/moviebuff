"""Turn a Letterboxd archive into entries.

The archive says the same thing about one film in several files, and the files
do not agree about how much they know. A diary line carries the day the member
says they watched it; a ratings line carries only the day the grade was typed
in. So the files are folded together in order of what each is worth, and the
first answer to a question is the one kept.

Letterboxd's export carries no identifier anything else can read — its ``boxd.it``
link names the member's own log, not the film — so every entry leaves here with
its title and its year and nothing more. Finding the film is the matcher's job.
"""

from __future__ import annotations

from connectors.letterboxd_export import (
    DIARY,
    RATINGS,
    REVIEWS,
    WATCHED,
    WATCHLIST,
    read_archive,
)
from moviebuff.catalogues import MOVIE

from . import WATCHED as SHELF_WATCHED
from . import WATCHLIST as SHELF_WATCHLIST
from . import Entry, parse_date

# Read best first. A review says everything a grade says and more; a diary line
# is dated by the member where a ratings line is dated by the day it was entered.
# What an earlier file already answered, a later one may not overwrite.
ORDER = (REVIEWS, DIARY, RATINGS, WATCHED, WATCHLIST)

# Letterboxd already grades out of five, in halves — the scale this project uses.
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
    return [_entry(found) for found in merged.values()]


def _key(row) -> str:
    """What counts as the same film across the files.

    The title and the year, because that is all every file carries. The address
    cannot serve: each file gives its own row's address, so one film has a
    different one in each of them.
    """
    return f"{row.name.casefold()}␟{row.year or ''}"


def _fold(merged, row, origin):
    """Add what this row knows to what the film is already known to be."""
    found = merged.setdefault(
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
        },
    )
    # A film on the watchlist and nowhere else is one to watch; a film in any
    # other file has been seen, and being on the watchlist too does not unsee it.
    if origin == WATCHLIST:
        found["shelf"] = found["shelf"] or SHELF_WATCHLIST
    else:
        found["shelf"] = SHELF_WATCHED
    if found["rating"] is None:
        found["rating"] = _rating(row.rating)
    if not found["review"]:
        found["review"] = row.review
    # Only the diary's "Watched Date" says when a film was seen. The "Date" every
    # file carries is the day the row was written on Letterboxd — the day a film
    # was ticked, rated or added to the watchlist — and taking it for the viewing
    # dated years of history to the afternoon somebody filled in their account.
    if found["watched_date"] is None:
        found["watched_date"] = parse_date(row.watched_date)
    found["rewatch"] = found["rewatch"] or row.rewatch


def _entry(found) -> Entry:
    return Entry(
        # The film's own address on Letterboxd is not in the export, so what
        # names the row is the title and year it was folded on — stable across
        # two exports of the same account, which is what a re-import needs.
        source_ref=_reference(found),
        kind=MOVIE,
        title=found["name"],
        year=found["year"],
        shelf=found["shelf"],
        rating=found["rating"],
        review=found["review"],
        watched_date=found["watched_date"],
        rewatch=found["rewatch"],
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
