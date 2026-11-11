"""What the year tab of a member's own page draws, gathered in one place.

The figures come from :mod:`moviebuff.year_review` and
:mod:`moviebuff.year_against`, where each mark goes from
:mod:`moviebuff.year_charts`. Kept out of the profile view, which only asks for
this and hands it to its template.
"""

from __future__ import annotations

import datetime

from django.utils.dates import WEEKDAYS

from moviebuff import year_charts
from moviebuff.catalogue_language import genre_name
from moviebuff.year_against import against_others
from moviebuff.year_review import (
    best_rated,
    caught_up,
    days_watched,
    decades,
    favourite_weekday,
    genres,
    longest_run,
    most_seen_people,
    read_year,
    series,
    totals,
    undated,
    wall,
    years_logged,
)

# What a block shows before "see all": a top, not a list.
FACES = 4
SERIES_ROWS = 6


def asked_year(request, years: list[int], today: datetime.date) -> int:
    """The year the address asks for, the current one when it asks for none it holds."""
    try:
        year = int(request.GET.get("year", ""))
    except ValueError:
        return today.year
    return year if year in years else today.year


def _versus(compared: dict) -> dict:
    for row in compared["rows"]:
        row["mine_x"] = year_charts.on_stars(row["mine"])
        row["others_x"] = year_charts.on_stars(row["others"])
        row["from_x"] = min(row["mine_x"], row["others_x"])
        row["to_x"] = max(row["mine_x"], row["others_x"])
    compared["ticks"] = [(star, year_charts.on_stars(star)) for star in range(1, 6)]
    return compared


def _series(user, read, until):
    rows, longest = series(user, read)
    drawn = []
    for row in rows:
        mark = None
        if longest and longest[0].pk == row.show.pk:
            mark = year_charts.on_track(longest[1])
        drawn.append({"row": row, "spans": year_charts.spans(row.months), "evening": mark})
    return {
        "rows": drawn[:SERIES_ROWS],
        "more": drawn[SERIES_ROWS:],
        "longest": longest,
        "today_x": year_charts.on_track(until) if until else None,
    }


def _genres(read) -> list[dict]:
    counted = genres(read)
    laid = year_charts.ribbon([(genre_name(key) if key else "", n) for key, n in counted])
    for part, (key, _n) in zip(laid, counted, strict=True):
        part["key"] = key
    return laid


def _deltas(figures, before) -> dict | None:
    if before is None:
        return None
    return {key: figures[key] - before[key] for key in ("films", "episodes")}


def year_page(user, request, today: datetime.date) -> dict:
    """Everything the year tab draws, for the member whose page it is."""
    years = sorted({today.year, *years_logged(user)}, reverse=True)
    year = asked_year(request, years, today)
    until = today if year == today.year else None
    read = read_year(user, year)
    figures = totals(read)
    before = totals(read_year(user, year - 1)) if year - 1 in years else None
    days = days_watched(read)
    run, run_start = longest_run(days)
    weekday = favourite_weekday(days)
    eras, oldest, newest = decades(read)
    directors, actors = most_seen_people(read)
    caught, waiting_since = caught_up(user, read)
    return {
        "year": year,
        "years": years,
        "until": until,
        "empty": not (figures["films"] or figures["episodes"]),
        "totals": figures,
        "deltas": _deltas(figures, before),
        "weeks": year_charts.calendar_weeks(year, days, until),
        "months": year_charts.calendar_months(year, days, until),
        "run": run,
        "run_start": run_start,
        "weekday": WEEKDAYS[weekday] if weekday is not None else "",
        "versus": _versus(against_others(user, read)),
        "genres": _genres(read),
        "eras": year_charts.columns(eras),
        "oldest": oldest,
        "newest": newest,
        "best": best_rated(read),
        "directors": directors,
        "actors": actors,
        "faces": FACES,
        "series": _series(user, read, until),
        "month_starts": [datetime.date(year, month, 1) for month in range(1, 13)],
        "wall": wall(read),
        "caught": caught,
        "waiting_since": waiting_since,
        "undated": undated(user),
    }
