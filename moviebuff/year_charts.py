"""Where each mark of a member's year is drawn, worked out before the template.

The page's stylesheet takes no inline style, so a bar cannot be given its width
in the markup: every chart is an SVG whose shapes carry their own coordinates,
and those are computed here, where they can be tested without a browser.
Horizontal positions are percentages of the chart's width, which SVG accepts on
an element without a viewBox and which keeps a circle round however wide the
screen is.
"""

from __future__ import annotations

import datetime

# How many titles in a day each shade of the calendar starts at.
SHADES = (1, 2, 4, 8)
CELL = 15
# The calendar laid out as months, three across, for a screen too narrow for
# fifty-three weeks in a row.
MONTH_CELL = 13
MONTH_BLOCK = (100, 98)
BAR_HEIGHT = 100
# The fewest columns a chart is divided into, however few things it counts.
FEWEST_COLUMNS = 7
# How far in from each end of a track a grade of nought or five is drawn, in percent.
TRACK_EDGE = 3


def shade(count: int) -> int:
    """How dark a day is drawn: 0 for nothing seen, up to 4."""
    return sum(count >= floor for floor in SHADES)


def _level(day, days, until):
    return "future" if until and day > until else shade(days.get(day, 0))


def _cell(x, y, day, days, until, titles):
    return {
        "x": x,
        "y": y,
        "day": day,
        "count": days.get(day, 0),
        "level": _level(day, days, until),
        "titles": (titles or {}).get(day, []),
    }


def calendar_weeks(year: int, days, until: datetime.date | None = None, titles=None) -> dict:
    """The year as weeks side by side, Monday at the top, one cell a day."""
    first = datetime.date(year, 1, 1)
    monday = first - datetime.timedelta(days=first.weekday())
    cells, months = [], []
    day = first
    while day.year == year:
        week, weekday = divmod((day - monday).days, 7)
        if day.day == 1:
            months.append({"x": week * CELL, "day": day})
        cells.append(_cell(week * CELL, 16 + weekday * CELL, day, days, until, titles))
        day += datetime.timedelta(days=1)
    width = (cells[-1]["x"] + CELL) if cells else 0
    return {"cells": cells, "months": months, "width": width, "height": 16 + 7 * CELL}


def calendar_months(year: int, days, until: datetime.date | None = None, titles=None) -> dict:
    """The year as twelve small months, three across."""
    cells, months = [], []
    for month in range(1, 13):
        left = (month - 1) % 3 * MONTH_BLOCK[0]
        top = (month - 1) // 3 * MONTH_BLOCK[1]
        day = datetime.date(year, month, 1)
        months.append({"x": left, "y": top + 9, "day": day})
        row = 0
        while day.month == month:
            x, y = left + day.weekday() * MONTH_CELL, top + 14 + row * MONTH_CELL
            cells.append(_cell(x, y, day, days, until, titles))
            row += day.weekday() == 6
            day += datetime.timedelta(days=1)
    width, height = 3 * MONTH_BLOCK[0], 4 * MONTH_BLOCK[1]
    return {"cells": cells, "months": months, "width": width, "height": height}


def ribbon(parts: list[tuple[str, int]]) -> list[dict]:
    """Lay counted parts end to end across the whole width, in percent."""
    total = sum(count for _, count in parts)
    if not total:
        return []
    laid, left = [], 0.0
    for index, (label, count) in enumerate(parts):
        width = count / total * 100
        laid.append(
            {
                "label": label,
                "count": count,
                "x": round(left, 2),
                "width": round(width, 2),
                "percent": round(width),
                "index": index,
            }
        )
        left += width
    return laid


def columns(counted: list[tuple[int, int]]) -> list[dict]:
    """One column per counted thing, as tall as its share of the tallest.

    A column is never wider than a seventh of the chart, so two decades do not
    turn into two slabs; the few there are sit in the middle.
    """
    if not counted:
        return []
    tallest = max(count for _, count in counted)
    share = 100 / max(len(counted), FEWEST_COLUMNS)
    start = (100 - share * len(counted)) / 2
    laid = []
    for index, (label, count) in enumerate(counted):
        height = max(3, round(count / tallest * BAR_HEIGHT))
        left = start + index * share
        laid.append(
            {
                "label": label,
                "count": count,
                "x": round(left + share * 0.1, 2),
                "width": round(share * 0.8, 2),
                "centre": round(left + share / 2, 2),
                "y": BAR_HEIGHT - height,
                "height": height,
                "top": count == tallest,
            }
        )
    return laid


def spans(months: set[int]) -> list[dict]:
    """Months in a row joined into one bar, each placed on a twelve-month track."""
    laid, start, previous = [], None, None
    for month in sorted(months):
        if start is None:
            start = month
        elif month != previous + 1:
            laid.append(_span(start, previous))
            start = month
        previous = month
    if start is not None:
        laid.append(_span(start, previous))
    return laid


def _span(first: int, last: int) -> dict:
    return {"x": round((first - 1) / 12 * 100, 2), "width": round((last - first + 1) / 12 * 100, 2)}


def on_track(day: datetime.date) -> float:
    """Where a day falls on a twelve-month track, in percent."""
    start = datetime.date(day.year, 1, 1)
    length = (datetime.date(day.year + 1, 1, 1) - start).days
    return round((day - start).days / length * 100, 2)


def on_stars(grade: float) -> float:
    """Where a grade out of five falls on a track, in percent.

    Kept off the very edges, where a dot would be cut in half.
    """
    return round(TRACK_EDGE + min(max(grade, 0.0), 5.0) / 5 * (100 - 2 * TRACK_EDGE), 2)
