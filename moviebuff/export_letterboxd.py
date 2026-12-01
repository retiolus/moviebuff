"""A member's films as the CSV files Letterboxd imports, readable back by this site.

A cell starting with ``=``, ``+``, ``@``, a tab or CR gets an apostrophe: spreadsheets run formulas.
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

# What a spreadsheet reads as a formula; not "-", which real titles start with.
FORMULA_STARTS = ("=", "+", "@", "\t", "\r")


def letterboxd_files(user) -> dict[str, str]:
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
        # Letterboxd keeps a day or nothing: a month or year written as a day would be a date the
        # member never gave.
        on = viewing.watched_day if viewing.watched_precision == Precision.DAY else None
        day = on.isoformat() if on else ""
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
    if value is None or value <= 0:
        return ""
    return f"{min(max(round(value * 2) / 2, 0.5), 5.0):.1f}"


def _safe(text: str) -> str:
    return f"'{text}" if text.startswith(FORMULA_STARTS) else text
