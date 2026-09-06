"""Reading TMDB's release list, which dates a film once per country and per kind.

Two different questions come out of the same payload, and this is the one place
either is asked. "When could I see this at all" is the earliest of a kind
anywhere, and is what the film's own page shows a reader whose country nobody
knows. "When does it open here" is a day in one country, and is what a calendar
shows a member who has said where they read from.

The two are kept apart on purpose, and they behave differently when TMDB
changes its mind: the earliest anywhere is a thing that happened, and a
withdrawal does not unhappen it, while a date in one country is a claim that
has to be able to disappear.
"""

from __future__ import annotations

import datetime

from django.db import transaction

from .models import Movie, MovieRelease

# TMDB numbers the kinds of release. Type 3 is the theatrical run; the limited
# run that sometimes precedes it (2) and the premiere (1) are not what "in
# cinemas" means to somebody looking for a ticket, and 6 is a broadcast, which
# is a thing a series has and a film does not.
CINEMA_RELEASE = 3
DIGITAL_RELEASE = 4
PHYSICAL_RELEASE = 5

TMDB_KINDS = {
    CINEMA_RELEASE: MovieRelease.CINEMA,
    DIGITAL_RELEASE: MovieRelease.DIGITAL,
    PHYSICAL_RELEASE: MovieRelease.PHYSICAL,
}

# A film is carried by three services in one country and by fifteen in another.
# The calendar has room for the name of one; a few more are kept so the row does
# not have to be refetched the day the first one drops it.
MAX_PROVIDERS = 3


def release_day(stamp):
    """Read the calendar day out of a TMDB timestamp."""
    try:
        return datetime.date.fromisoformat((stamp or "")[:10])
    except (TypeError, ValueError):
        return None


def home_releases(payload):
    """The earliest digital and physical release TMDB knows of, in any country.

    TMDB dates a release country by country, and a page with no reader country
    has no way to pick one. The earliest is the only answer that does not
    pretend to: the day the film first became watchable at home, somewhere.
    """
    earliest = {}
    for country, kind, day in _rows(payload):
        del country
        if kind in (MovieRelease.DIGITAL, MovieRelease.PHYSICAL):
            if day < earliest.get(kind, datetime.date.max):
                earliest[kind] = day
    return earliest.get(MovieRelease.DIGITAL), earliest.get(MovieRelease.PHYSICAL)


def country_releases(payload, countries):
    """Map ``(country, kind)`` to the day it happened, for the countries asked for.

    The earliest when a country lists a kind twice: a re-release files a second
    theatrical run years later, and the day a film opened is the first one.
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

    Anything undated, or of a kind this server does not keep, is passed over —
    TMDB is free to number a kind nobody here has a word for.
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

    A date TMDB has withdrawn is withdrawn here, which is the opposite of the
    rule the three columns on the row keep. Both are right: "the earliest
    anywhere, ever" survives a withdrawal, and "the day it opens in France"
    stops being true the moment France stops saying it.

    Only the countries in ``countries`` are touched. A row for somewhere nobody
    here reads from is left alone rather than deleted, so narrowing the served
    set does not throw away what a later reader will want back.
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
    """Record where a subscription carries ``movie``, per country.

    Written with ``update_fields`` because the caller has already saved the row
    and a second full save would rewrite every column it just settled.
    """
    providers = tmdb_providers(payload, countries)
    if providers == movie.watch_providers:
        return
    movie.watch_providers = providers
    Movie.objects.filter(pk=movie.pk).update(watch_providers=providers)


def tmdb_providers(payload, countries):
    """Keep the names of the services a subscription carries a title on.

    Only ``flatrate``: "where it is included in something I already pay for" is
    what a calendar means by a platform. Rent and buy are a shop, and a film is
    for sale everywhere the day it leaves cinemas, which says nothing.

    The appended section arrives under the path fragment itself — TMDB names it
    ``watch/providers`` — and both spellings are read because nothing here has
    ever seen the payload, and a missing platform must degrade to no name at all
    rather than to an error on a page.
    """
    section = (payload or {}).get("watch/providers") or (payload or {}).get("watch_providers")
    results = (section or {}).get("results") or {}
    found = {}
    for code in countries:
        code = code.upper()
        names = [
            entry["provider_name"]
            for entry in (results.get(code) or {}).get("flatrate") or []
            if entry.get("provider_name")
        ]
        if names:
            found[code] = names[:MAX_PROVIDERS]
    return found
