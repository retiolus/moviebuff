"""What the year tab of a member's own page draws, gathered in one place."""

from __future__ import annotations

import datetime

from django.utils.dates import WEEKDAYS

from moviebuff import year_charts
from moviebuff.catalogue_language import genre_name
from moviebuff.year_against import against_others, best_by_others
from moviebuff.year_facts import Facts, gather
from moviebuff.year_review import (
    FEWEST_VIEWINGS,
    best_rated,
    days_watched,
    decades,
    favourite_weekday,
    genres,
    longest_run,
    most_seen_people,
    recap_opens_on,
    recap_year,
    seen,
    series,
    titles_by_day,
    titles_seen_in,
    totals,
    undated,
    wall,
    years_logged,
)
from moviebuff.year_titles import extremes, grade_rows
from moviebuff.year_world import countries, languages
from movies.models import Watchlist
from tv.selectors import watchlist_shows

# Poster sizes on the year's wall by how many films it holds: a long year shrinks to fit.
WALL_SIZES = ((12, "is-large"), (40, "is-medium"), (100, "is-small"))

# How many years the switch above the page offers, the one being read always among them.
YEARS_OFFERED = 6
# Fewer days dated to the day than this, and a favourite weekday is a coin toss.
WEEKDAY_FROM = 8

# What a block shows before "see all": a top, not a list.
FACES = 4
SERIES_ROWS = 6


def asked_year(request, years: list[int]) -> int | None:
    """The year the address asks for, ``None`` when it asks for none the member holds."""
    try:
        year = int(request.GET.get("year", ""))
    except ValueError:
        return None
    return year if year in years else None


def opening_year(user, years: list[int], today: datetime.date) -> int:
    """The year the tab opens on: the last one, if it took shape, while its recap can be made
    again and while the new one has not.
    """
    last = today.year - 1
    if last not in years or titles_seen_in(user, last) < FEWEST_VIEWINGS:
        return today.year
    if recap_year(today) == last or titles_seen_in(user, today.year) < FEWEST_VIEWINGS:
        return last
    return today.year


def _versus(compared: dict) -> dict:
    for row in compared["rows"]:
        row["mine_x"] = year_charts.on_stars(row["mine"])
        row["others_x"] = year_charts.on_stars(row["others"])
        row["from_x"] = min(row["mine_x"], row["others_x"])
        row["to_x"] = max(row["mine_x"], row["others_x"])
    compared["ticks"] = [(star, year_charts.on_stars(star)) for star in range(1, 6)]
    return compared


def _series(read, finished, until):
    rows, longest = series(read, finished)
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


def has_watchlist(user) -> bool:
    """Whether the member has anything on their watchlist, film or series."""
    return Watchlist.objects.live().filter(user=user).exists() or bool(watchlist_shows(user))


def offered_years(years: list[int], year: int) -> list[int]:
    """The newest years, oldest first, with the one being read kept in."""
    newest = years[:YEARS_OFFERED]
    if year not in newest:
        newest = [*newest[: YEARS_OFFERED - 1], year]
    return sorted(newest)


def wall_size(films: int) -> str:
    """The class that sizes the wall's posters for a year of ``films`` films."""
    for most, size in WALL_SIZES:
        if films <= most:
            return size
    return "is-tiny"


def draw(facts: Facts, until: datetime.date | None = None) -> dict:
    """Everything a year draws from its facts: the tab and a shared recap alike.

    ``until`` is today while the year is still running, and greys out its rest.
    """
    read = facts.read
    year = read.year
    figures = totals(read)
    days = days_watched(read)
    titles = titles_by_day(read)
    run, run_start = longest_run(days)
    weekday = favourite_weekday(days) if len(days) >= WEEKDAY_FROM else None
    directors, actors = most_seen_people(read)
    return {
        "year": year,
        "until": until,
        "empty": not (figures["films"] or figures["episodes"]),
        "totals": figures,
        "tiles": sum(bool(figures[key]) for key in ("films", "episodes", "hours", "reviews")),
        "deltas": _deltas(figures, facts.before),
        "has_days": bool(days),
        "weeks": year_charts.calendar_weeks(year, days, until, titles),
        "months": year_charts.calendar_months(year, days, until, titles),
        "run": run,
        "run_start": run_start,
        "weekday": WEEKDAYS[weekday] if weekday is not None else "",
        "versus": _versus(against_others(facts.grades, facts.others)),
        "genres": _genres(read),
        "eras": year_charts.columns(decades(read)),
        "extremes": extremes(read),
        "grades": grade_rows(facts.grades),
        "countries": countries(read),
        "languages": languages(read),
        "best": best_rated(facts.grades, times=facts.times, others=facts.others),
        "best_by_others": [] if facts.grades else best_by_others(seen(read), facts.others),
        "directors": directors,
        "actors": actors,
        "faces": FACES,
        "series": _series(read, facts.finished, until),
        "month_starts": [datetime.date(year, month, 1) for month in range(1, 13)],
        "wall": wall(read),
        "wall_size": wall_size(figures["films"]),
        "caught": facts.caught,
        "waiting_since": facts.waiting_since,
    }


def year_page(user, request, today: datetime.date) -> dict:
    """Everything the year tab draws, for the member whose page it is."""
    years = sorted({today.year, *years_logged(user)}, reverse=True)
    year = asked_year(request, years) or opening_year(user, years, today)
    page = draw(gather(user, year, before=year - 1 in years), today if year == today.year else None)
    seen = page["totals"]["films"] + page["totals"]["episodes"]
    # The year under way draws nothing below a few viewings: a nudge says what to do instead.
    page["starting"] = year == today.year and seen < FEWEST_VIEWINGS
    # Before its recap opens, the year under way keeps its verdict for then.
    page["opens_on"] = recap_opens_on(year) if today < recap_opens_on(year) else None
    page["seen"], page["needed"] = seen, FEWEST_VIEWINGS
    page["missing"] = FEWEST_VIEWINGS - seen
    # Somebody who already listed what they mean to see is sent there first.
    page["has_watchlist"] = page["starting"] and has_watchlist(user)
    page["years"] = offered_years(years, year)
    page["shelf"] = "?tab=watched"
    page["undated"] = undated(user)
    return page
