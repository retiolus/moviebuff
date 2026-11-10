"""A member's films as the CSV files Letterboxd imports, for the archive they ask for.

The columns are the ones :mod:`connectors.letterboxd_export` reads, which are the
ones Letterboxd writes: so what leaves here can be imported there, and read back
here. Films only: Letterboxd has no series, which are in ``series.json`` instead.

One exception: a title or a review that starts with ``=``, ``+``, ``@``, a tab or a
carriage return is written with an apostrophe in front, which a spreadsheet opening
the file shows as text rather than running. Such a title does not match until the
apostrophe is taken off; the archive's README says so. A leading ``-`` is left alone:
real titles and reviews start with one far more often, and these files are made for
Letterboxd and the importer here, where they must come back as they left.

A grade is stored out of five in halves, which is Letterboxd's scale, so nothing is
converted but the rounding a stored grade off the half-star scale needs — the rule
the grade form applies when it shows one. A grade of zero says nothing and is left out,
as the import reads it.
"""

from __future__ import annotations

import csv
import io

from django.utils import timezone

from movies.models import Watched, Watchlist

from .viewing_dates import OLDEST_FIRST, Precision

DIARY_COLUMNS = (
    "Date",
    "Name",
    "Year",
    "Letterboxd URI",
    "Rating",
    "Rewatch",
    "Tags",
    "Watched Date",
)
WATCHED_COLUMNS = ("Date", "Name", "Year", "Letterboxd URI")
RATINGS_COLUMNS = ("Date", "Name", "Year", "Letterboxd URI", "Rating")
REVIEWS_COLUMNS = (
    "Date",
    "Name",
    "Year",
    "Letterboxd URI",
    "Rating",
    "Rewatch",
    "Review",
    "Tags",
    "Watched Date",
)
WATCHLIST_COLUMNS = WATCHED_COLUMNS

# What a spreadsheet reads as a formula when a cell starts with it. A film's title can
# come from another server, and the file is opened by double-clicking it.
FORMULA_STARTS = ("=", "+", "@", "\t", "\r")


def letterboxd_files(user) -> dict[str, str]:
    """Return the five files, by their path in the archive."""
    viewings = list(
        Watched.objects.filter(user=user).select_related("movie").order_by(*OLDEST_FIRST)
    )
    diary, reviews, watched, ratings = [], [], {}, {}
    seen: set[int] = set()
    for viewing in viewings:
        movie = viewing.movie
        rewatch = "Yes" if movie.pk in seen else ""
        seen.add(movie.pk)
        name, year = _safe(movie.title), _year(movie)
        logged = _day(viewing.created_at or viewing.watched_date)
        # Letterboxd keeps a day or nothing: a month or a year written as a day
        # would be a date this member never gave, so it goes over as undated.
        day = _day(viewing.watched_date) if viewing.watched_precision == Precision.DAY else ""
        rating = _grade(viewing.rating)
        diary.append(
            {
                "Date": logged,
                "Name": name,
                "Year": year,
                "Letterboxd URI": "",
                "Rating": rating,
                "Rewatch": rewatch,
                "Tags": "",
                "Watched Date": day,
            }
        )
        watched.setdefault(movie.pk, {"Date": day or logged, "Name": name, "Year": year})
        if rating:
            ratings[movie.pk] = {"Date": logged, "Name": name, "Year": year, "Rating": rating}
        if viewing.review.strip():
            reviews.append({**diary[-1], "Review": _safe(viewing.review)})
    return {
        "letterboxd/diary.csv": _csv(DIARY_COLUMNS, diary),
        "letterboxd/watched.csv": _csv(WATCHED_COLUMNS, watched.values()),
        "letterboxd/ratings.csv": _csv(RATINGS_COLUMNS, ratings.values()),
        "letterboxd/reviews.csv": _csv(REVIEWS_COLUMNS, reviews),
        "letterboxd/watchlist.csv": _csv(WATCHLIST_COLUMNS, _on_the_watchlist(user)),
    }


def _on_the_watchlist(user) -> list[dict]:
    rows = Watchlist.objects.live().filter(user=user).select_related("movie").order_by("added_date")
    return [
        {
            "Date": _day(entry.added_date),
            "Name": _safe(entry.movie.title),
            "Year": _year(entry.movie),
        }
        for entry in rows
    ]


def _csv(columns, rows) -> str:
    out = io.StringIO(newline="")
    writer = csv.DictWriter(out, fieldnames=columns, restval="", lineterminator="\n")
    writer.writeheader()
    writer.writerows(rows)
    return out.getvalue()


def _day(moment) -> str:
    return timezone.localtime(moment).date().isoformat() if moment else ""


def _year(movie) -> str:
    return str(movie.release_date.year) if movie.release_date else ""


def _grade(value) -> str:
    """Return a grade as Letterboxd writes it, from 0.5 to 5, or nothing for no grade."""
    if value is None or value <= 0:
        return ""
    return f"{min(max(round(value * 2) / 2, 0.5), 5.0):.1f}"


def _safe(text: str) -> str:
    return f"'{text}" if text.startswith(FORMULA_STARTS) else text
