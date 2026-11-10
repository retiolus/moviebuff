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
import math
import re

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
# A title's page has room for one row of logos; past that the row is a wall. A
# few places are kept for what costs nothing, which an American cable series
# listed on ten subscriptions would otherwise push off the row.
MAX_SUBSCRIPTIONS = 6
MAX_FREE = 3

# TMDB's groups, in the order a reader is shown them. "Included in something I
# already pay for" first, then what costs nothing at all. Rent and buy are left
# out: a film is for sale everywhere the day it leaves cinemas, which says
# nothing about where to watch it.
SUBSCRIPTION_GROUPS = ("flatrate",)
FREE_GROUPS = ("free", "ads")

# A service resold inside another one's app: TMDB lists "MUBI Amazon Channel"
# as a service of its own. It is MUBI, and is shown as MUBI's one way in only
# when MUBI itself is not listed.
RESOLD_SUFFIXES = (" Amazon Channel", " Apple TV Channel", " Roku Premium Channel")

# Services TMDB spells one way when listed directly and another when resold,
# keyed as :func:`_key` reads them.
SAME_SERVICE = {"animedigitalnetwork": "animationdigitalnetwork", "hbomax": "max"}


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
    """Record where ``movie`` can be watched without buying it, per country.

    Written with ``update_fields`` because the caller has already saved the row
    and a second full save would rewrite every column it just settled.
    """
    providers = tmdb_providers(payload, countries)
    if providers == movie.watch_providers:
        return
    movie.watch_providers = providers
    Movie.objects.filter(pk=movie.pk).update(watch_providers=providers)


def tmdb_providers(payload, countries):
    """Keep the services a subscription or nothing at all carries a title on.

    Each is ``{"name", "logo", "free"}``: the logo is TMDB's image path, and
    ``free`` tells arte.tv apart from Netflix. Subscriptions lead, each group in
    TMDB's own order.

    The appended section arrives under the path fragment itself — TMDB names it
    ``watch/providers`` — and both spellings are read because nothing here has
    ever seen the payload, and a missing platform must degrade to no name at all
    rather than to an error on a page.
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
    """One country's offers, a service named once however many plans it sells."""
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
    """The first few of each kind, still in the order they were ranked."""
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
    """TMDB's rank for an entry; one it gave no rank goes after those it did."""
    rank = entry.get("display_priority")
    return rank if isinstance(rank, int) and not isinstance(rank, bool) else math.inf


def _keep(offers, offer):
    """Add ``offer`` unless the row already names the service it sells.

    TMDB files "Netflix basic with Ads" and "HBO Max Amazon Channel" as services
    of their own, and a row of logos showing Netflix twice says nothing twice.
    The service's own listing stands for its plans and its resellers, wherever
    the first of them was ranked, and is free if any of them is.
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
    """The name of the service an offer sells, a reseller's suffix taken off."""
    for suffix in RESOLD_SUFFIXES:
        if name.endswith(suffix):
            return name.removesuffix(suffix).strip()
    return name


def _key(name):
    """What two spellings of one service share: "France TV" is france.tv, M6plus is M6+."""
    key = re.sub(r"[\W_]", "", name.casefold().replace("+", "plus"))
    return SAME_SERVICE.get(key, key or name)
