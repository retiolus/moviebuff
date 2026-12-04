"""A member's release calendar as an iCalendar feed (RFC 5545).

DTSTAMP is the UTC day, not the read, so an unchanged calendar keeps its ETag.
"""

from __future__ import annotations

import datetime
from urllib.parse import urlparse

from django.conf import settings
from django.utils.translation import gettext as _

from fedi.utils import absolute_url

# X-PUBLISHED-TTL is the name Outlook and Google read.
REFRESH = "PT6H"

# RFC 5545 §3.1: counted in octets.
LINE_OCTETS = 75


# RFC 5545 allows no control character in a value but tab; line breaks are escaped.
_CONTROLS = dict.fromkeys(code for code in [*range(0x20), 0x7F] if code not in (0x09, 0x0A, 0x0D))


def escape(text: str) -> str:
    """``text`` as an iCalendar TEXT value (RFC 5545 §3.3.11)."""
    return (
        text.translate(_CONTROLS)
        .replace("\\", "\\\\")
        .replace(";", "\\;")
        .replace(",", "\\,")
        .replace("\r\n", "\\n")
        .replace("\n", "\\n")
        .replace("\r", "\\n")
    )


def fold(line: str) -> str:
    """``line`` folded into octet-bounded pieces, each continuation led by a space."""
    pieces = []
    current = ""
    room = LINE_OCTETS
    for char in line:
        if len((current + char).encode()) > room:
            pieces.append(current)
            current = ""
            # The leading space of a continuation counts toward its 75 octets.
            room = LINE_OCTETS - 1
        current += char
    pieces.append(current)
    return "\r\n ".join(pieces)


def summary(entry: dict) -> str:
    return f"{entry['title']} · {entry['detail'] or entry['note']}"


def description(entry: dict, url: str) -> str:
    lines = [entry.get("name", ""), entry["where"]]
    if entry["country_name"]:
        lines.append(f"{entry['flag']} {entry['country_name']}")
    elif entry["kind"] == "movie":
        lines.append(_("first anywhere"))
    lines.append(url)
    return "\n".join(line for line in lines if line)


def feed(entries: list[dict], *, stamped: datetime.datetime, member: int) -> str:
    """The ``.ics`` body for ``entries``; ``member`` is in every UID so two feeds never merge."""
    host = urlparse(settings.ACTIVITYPUB_DOMAIN).netloc
    stamp = f"{stamped.astimezone(datetime.UTC):%Y%m%d}T000000Z"
    lines = [
        "BEGIN:VCALENDAR",
        "VERSION:2.0",
        "PRODID:-//MovieBuff//Release calendar//EN",
        "CALSCALE:GREGORIAN",
        "METHOD:PUBLISH",
        "NAME:MovieBuff",
        "X-WR-CALNAME:MovieBuff",
        f"REFRESH-INTERVAL;VALUE=DURATION:{REFRESH}",
        f"X-PUBLISHED-TTL:{REFRESH}",
    ]
    for entry in entries:
        url = absolute_url(entry["href"])
        day = entry["day"]
        lines += [
            "BEGIN:VEVENT",
            f"UID:{entry['key']}-{member}@{host}",
            f"DTSTAMP:{stamp}",
            f"DTSTART;VALUE=DATE:{day:%Y%m%d}",
            f"DTEND;VALUE=DATE:{day + datetime.timedelta(days=1):%Y%m%d}",
            f"SUMMARY:{escape(summary(entry))}",
            f"DESCRIPTION:{escape(description(entry, url))}",
            f"URL:{url}",
            # A film opening is not an appointment: it must not mark the day busy.
            "TRANSP:TRANSPARENT",
            "END:VEVENT",
        ]
    lines.append("END:VCALENDAR")
    return "".join(f"{fold(line)}\r\n" for line in lines)
