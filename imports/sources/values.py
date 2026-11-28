"""Read one value of an uploaded file, which may hold anything where a number or a day belongs."""

from __future__ import annotations

import datetime

from django.utils import timezone

# The years a title is believed to come out in: past them it is a typing slip or a placeholder.
YEARS = (1870, 2200)

# Past this many digits Python refuses to read a number; no bound here needs more.
MAX_DIGITS = 20


def part(record, key: str) -> dict:
    """Return the object ``record`` holds under ``key``, or an empty one."""
    value = record.get(key) if isinstance(record, dict) else None
    return value if isinstance(value, dict) else {}


def rows(value) -> list[dict]:
    """Return the objects of a list, leaving out anything else it holds."""
    return [row for row in value if isinstance(row, dict)] if isinstance(value, list) else []


def text(value) -> str:
    return value.strip() if isinstance(value, str) else ""


def ident(value) -> str:
    """Return a key the source writes as text or as a whole number, else an empty one."""
    if isinstance(value, int) and not isinstance(value, bool):
        return str(value)
    return text(value)


def number(value, highest: int) -> int | None:
    """Return a whole number from zero to ``highest``, as a number or in digits, else ``None``."""
    if isinstance(value, bool):
        return None
    if isinstance(value, str):
        value = value.strip()
        if not (value.isascii() and value.isdigit()) or len(value) > MAX_DIGITS:
            return None
        value = int(value)
    if not isinstance(value, int) or not 0 <= value <= highest:
        return None
    return value


def year(value) -> int | None:
    found = number(value, YEARS[1])
    return found if found is not None and found >= YEARS[0] else None


def out_of_ten(value) -> float | None:
    """Read a grade out of ten onto this project's five, in halves; ``None`` for no grade."""
    if isinstance(value, bool) or not isinstance(value, int | float | str):
        return None
    try:
        found = float(value)
    except (ValueError, OverflowError):
        return None
    if not 1 <= found <= 10:
        return None
    return round(found) / 2


def day(value) -> datetime.date | None:
    """Return the day here of a moment written with its zone, or ``None``."""
    if not isinstance(value, str):
        return None
    try:
        moment = datetime.datetime.fromisoformat(value.replace("Z", "+00:00"))
        if moment.tzinfo is None:
            return None
        # Midnight UTC is "on the release date": a western zone would shift it a day.
        if moment.astimezone(datetime.UTC).time() == datetime.time():
            return moment.astimezone(datetime.UTC).date()
        return timezone.localdate(moment)
    # A moment at the edge of the calendar has no neighbouring day.
    except (ValueError, OverflowError):
        return None


def utc_day(value) -> datetime.date | None:
    """Return the day here of a moment written in UTC, zone or not; a bare day stays itself."""
    found = text(value)
    try:
        return datetime.date.fromisoformat(found)
    except ValueError:
        pass
    try:
        moment = datetime.datetime.fromisoformat(found)
        return timezone.localdate(moment if moment.tzinfo else moment.replace(tzinfo=datetime.UTC))
    except (ValueError, OverflowError):
        return None


def epoch_day(value) -> datetime.date | None:
    """Return the day here of a moment written as seconds since 1970, or ``None``."""
    seconds = number(value, 2**40)
    if not seconds:
        return None
    try:
        return timezone.localdate(datetime.datetime.fromtimestamp(seconds, datetime.UTC))
    except (OverflowError, OSError, ValueError):
        return None
