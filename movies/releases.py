"""Reading TMDB's release list, which dates a film once per country and per kind.

The earliest anywhere survives a withdrawal; a date in one country must be able to disappear.
"""

from __future__ import annotations

import datetime
import math
import re

from django.db import transaction

from .models import Movie, MovieRelease

# TMDB's kinds: 3 is the theatrical run; 2 and 1 (limited run, premiere) are not "in cinemas"; 6 is
# a broadcast. Any of them makes a film out.
CINEMA_RELEASE = 3
DIGITAL_RELEASE = 4
PHYSICAL_RELEASE = 5

TMDB_KINDS = {
    CINEMA_RELEASE: MovieRelease.CINEMA,
    DIGITAL_RELEASE: MovieRelease.DIGITAL,
    PHYSICAL_RELEASE: MovieRelease.PHYSICAL,
}

# A title's page has room for one row of logos: a few places are kept for the free services.
MAX_SUBSCRIPTIONS = 6
MAX_FREE = 3

# TMDB's groups in reading order: what is included in a subscription, then what costs nothing.
# Rent and buy are left out: a film is for sale everywhere once it leaves cinemas.
SUBSCRIPTION_GROUPS = ("flatrate",)
FREE_GROUPS = ("free", "ads")

# A service resold inside another one's app ("MUBI Amazon Channel") is the service itself, shown
# only when the service itself is not listed.
RESOLD_SUFFIXES = (" Amazon Channel", " Apple TV Channel", " Roku Premium Channel")

# Services TMDB spells one way direct and another resold, keyed as :func:`_key` reads them.
SAME_SERVICE = {"animedigitalnetwork": "animationdigitalnetwork", "hbomax": "max"}


def release_day(stamp):
    try:
        return datetime.date.fromisoformat((stamp or "")[:10])
    except (TypeError, ValueError):
        return None


def home_releases(payload):
    """The earliest digital and physical release TMDB knows of, in any country."""
    earliest = {}
    for country, kind, day in _rows(payload):
        del country
        if kind in (MovieRelease.DIGITAL, MovieRelease.PHYSICAL):
            if day < earliest.get(kind, datetime.date.max):
                earliest[kind] = day
    return earliest.get(MovieRelease.DIGITAL), earliest.get(MovieRelease.PHYSICAL)


def first_shown(payload):
    """The earliest day TMDB dates the film anywhere, whatever the kind of release."""
    days = [
        release_day(release.get("release_date"))
        for entry in (payload or {}).get("results") or []
        for release in entry.get("release_dates") or []
    ]
    return min((day for day in days if day is not None), default=None)


def country_releases(payload, countries):
    """Map ``(country, kind)`` to the day it happened, for the countries asked for.

    The earliest when a country lists a kind twice: a re-release files a later theatrical run.
    """
    found = {}
    wanted = {code.upper() for code in countries}
    for country, kind, day in _rows(payload):
        if country not in wanted:
            continue
        key = (country, kind)
        if day < found.get(key, datetime.date.max):
            found[key] = day
    return found


def _rows(payload):
    """Yield ``(country, kind, day)`` for every dated release TMDB names.

    Undated releases and kinds this server does not keep are passed over.
    """
    for entry in (payload or {}).get("results") or []:
        country = (entry.get("iso_3166_1") or "").upper()
        for release in entry.get("release_dates") or []:
            kind = TMDB_KINDS.get(release.get("type"))
            day = release_day(release.get("release_date"))
            if country and kind and day:
                yield country, kind, day


def store_releases(movie, payload, countries) -> None:
    """Record when ``movie`` opens in each country asked for, and only those.

    A withdrawn date is withdrawn here. Countries not in ``countries`` are left alone.
    """
    wanted = {code.upper() for code in countries}
    if not wanted:
        return
    found = country_releases(payload, wanted)
    with transaction.atomic():
        for (country, kind), day in found.items():
            MovieRelease.objects.update_or_create(
                movie=movie, country=country, kind=kind, defaults={"day": day}
            )
        stale = MovieRelease.objects.filter(movie=movie, country__in=wanted)
        if found:
            for country, kind in found:
                stale = stale.exclude(country=country, kind=kind)
        stale.delete()


def store_providers(movie, payload, countries) -> None:
    """Record where ``movie`` can be watched without buying it, per country.

    ``update_fields``: the caller has saved the row and a full save would rewrite every column.
    """
    providers = tmdb_providers(payload, countries)
    if providers == movie.watch_providers:
        return
    movie.watch_providers = providers
    Movie.objects.filter(pk=movie.pk).update(watch_providers=providers)


def tmdb_providers(payload, countries):
    """Keep the services a subscription or nothing at all carries a title on.

    Both spellings of ``watch/providers`` are read: a missing platform must not error a page.
    """
    section = (payload or {}).get("watch/providers") or (payload or {}).get("watch_providers")
    results = section.get("results") if isinstance(section, dict) else None
    if not isinstance(results, dict):
        results = {}
    found = {}
    for code in countries:
        code = code.upper()
        country = results.get(code)
        offers = _offers(country if isinstance(country, dict) else {})
        if offers:
            found[code] = _capped(offers)
    return found


def _offers(country):
    offers = []
    for groups, free in ((SUBSCRIPTION_GROUPS, False), (FREE_GROUPS, True)):
        entries = [entry for group in groups for entry in _listed(country.get(group))]
        entries.sort(key=_rank)
        for entry in entries:
            name = entry.get("provider_name")
            logo = entry.get("logo_path")
            if isinstance(name, str) and name.strip():
                offer = {"name": name.strip(), "logo": logo if isinstance(logo, str) else ""}
                _keep(offers, {**offer, "free": free})
    return offers


def _capped(offers):
    room = {False: MAX_SUBSCRIPTIONS, True: MAX_FREE}
    kept = []
    for offer in offers:
        if room[offer["free"]]:
            room[offer["free"]] -= 1
            kept.append(offer)
    return kept


def _listed(entries):
    return (
        [entry for entry in entries if isinstance(entry, dict)] if isinstance(entries, list) else []
    )


def _rank(entry):
    rank = entry.get("display_priority")
    return rank if isinstance(rank, int) and not isinstance(rank, bool) else math.inf


def _keep(offers, offer):
    """Add ``offer`` unless the row already names the service it sells.

    TMDB files "Netflix basic with Ads" as a service: the listing covers its plans.
    """
    service = _service(offer["name"])
    for kept in offers:
        known = _service(kept["name"])
        if _key(service) == _key(known) or service.startswith(known + " "):
            kept["free"] = kept["free"] or offer["free"]
            if offer["name"] == service and kept["name"] != known:
                kept.update(name=offer["name"], logo=offer["logo"] or kept["logo"])
            return
    plans = [kept for kept in offers if _service(kept["name"]).startswith(service + " ")]
    if plans:
        plans[0].update(
            offer,
            logo=offer["logo"] or plans[0]["logo"],
            free=offer["free"] or any(kept["free"] for kept in plans),
        )
        offers[:] = [kept for kept in offers if not any(kept is plan for plan in plans[1:])]
        return
    offers.append(offer)


def _service(name):
    for suffix in RESOLD_SUFFIXES:
        if name.endswith(suffix):
            return name.removesuffix(suffix).strip()
    return name


def _key(name):
    """What two spellings of one service share: "France TV" is france.tv, M6plus is M6+."""
    key = re.sub(r"[\W_]", "", name.casefold().replace("+", "plus"))
    return SAME_SERVICE.get(key, key or name)
