"""The time zone a member's days are counted in: the one they chose, else their browser's."""

from __future__ import annotations

import functools
import zoneinfo
from importlib import resources
from pathlib import Path
from typing import TYPE_CHECKING

from django.utils import timezone
from django.utils.translation import gettext_lazy as _

if TYPE_CHECKING:
    import datetime

# The regions a member picks a city in; the database also holds fixed offsets and odd names.
REGIONS = {
    "Africa": _("Africa"),
    "America": _("America"),
    "Antarctica": _("Antarctica"),
    "Arctic": _("Arctic"),
    "Asia": _("Asia"),
    "Atlantic": _("Atlantic"),
    "Australia": _("Australia"),
    "Europe": _("Europe"),
    "Indian": _("Indian Ocean"),
    "Pacific": _("Pacific"),
}

# Where the browser leaves its zone for the next request (``static/js/time_zone.js``).
COOKIE_NAME = "moviebuff_time_zone"


@functools.cache
def _known() -> frozenset[str]:
    return frozenset(zoneinfo.available_timezones())


def is_known(name: str) -> bool:
    return name in _known()


@functools.cache
def _listed() -> frozenset[str]:
    """The zones of ``zone.tab``, one per place, without the old names kept as aliases."""
    sources: list = [Path(root) / "zone.tab" for root in zoneinfo.TZPATH]
    try:
        sources.append(resources.files("tzdata.zoneinfo") / "zone.tab")
    except ModuleNotFoundError:
        pass
    for source in sources:
        try:
            text = source.read_text(encoding="utf-8")
        except OSError:
            continue
        rows = (line.split("\t") for line in text.splitlines() if not line.startswith("#"))
        return frozenset(row[2] for row in rows if len(row) > 2) & _known()
    return frozenset(name for name in _known() if is_usable(name))


@functools.cache
def _cities() -> dict[str, list[tuple[str, str]]]:
    grouped: dict[str, list[tuple[str, str]]] = {region: [] for region in REGIONS}
    for name in sorted(_listed()):
        region, _slash, city = name.partition("/")
        if region in grouped:
            grouped[region].append((name, city.replace("_", " ").replace("/", " / ")))
    return grouped


def regions() -> list[tuple[str, list[tuple[str, str]]]]:
    """The zones offered in Settings, as ``(region, [(name, city)])``, cities in order."""
    return [(str(REGIONS[region]), cities) for region, cities in _cities().items()]


def is_offered(name: str) -> bool:
    return name == "UTC" or name in _listed()


def is_usable(name: str) -> bool:
    """Whether a browser's zone names a place: an old alias does, ``Factory`` does not."""
    region, _slash, city = name.partition("/")
    return name == "UTC" or (region in REGIONS and bool(city) and is_known(name))


def zone_named(name: str) -> datetime.tzinfo | None:
    return zoneinfo.ZoneInfo(name) if name and is_known(name) else None


def zone_of(user) -> datetime.tzinfo:
    """Return the zone ``user`` counts days in, or the server's for nobody in particular."""
    profile = getattr(user, "userprofile", None)
    chosen = getattr(profile, "time_zone", "") or getattr(profile, "browser_time_zone", "")
    return zone_named(chosen) or timezone.get_default_timezone()


def counting_days_for(user):
    """Count days in ``user``'s zone, for work done for them outside their own request."""
    return timezone.override(zone_of(user))


def server_day(moment: datetime.datetime | None = None) -> datetime.date:
    """The server's day, for what is counted by day whoever is signed in."""
    return timezone.localdate(moment, timezone.get_default_timezone())


def active_zone_name() -> str:
    """The zone days are counted in right now: the member's in their request or task."""
    return timezone.get_current_timezone_name()
