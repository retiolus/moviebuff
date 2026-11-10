"""Where a reader can watch a film or a series tonight, in their own country.

The services come from TMDB, which has them from JustWatch and requires that
name beside them. They are stored per country at every catalogue refresh (see
:func:`movies.releases.tmdb_providers`), and only for the countries somebody here
reads from. A country a member has just picked has nothing stored until the
title's next refresh, and until then the row says nothing rather than guess.

The reader's own media server leads the row when they have one. Nothing here
knows whether the title is on it — the link asks their server at the moment of
the click (see :mod:`connections.browse`) — so it is offered whatever TMDB says,
and a row that has nothing else to show still has that.
"""

from django.utils.translation import get_language

from movies.utils import tmdb_poster_url

from .countries import reference_country

LOGO_SIZE = "w92"


def watch_offers(providers, country):
    """The services ``country`` can watch on, as ``{"name", "logo", "free"}``.

    A row refreshed before logos were kept holds bare names, all of them
    subscriptions, until its title is next refreshed; a name still says where
    to watch.
    """
    offers = []
    for offer in (providers or {}).get((country or "").upper()) or []:
        if isinstance(offer, str):
            offer = {"name": offer}
        if offer.get("name"):
            offers.append(
                {
                    "name": offer["name"],
                    "logo": offer.get("logo") or "",
                    "free": bool(offer.get("free")),
                }
            )
    return offers


def where_to_watch(providers, *, tmdb_page, viewer=None, own=None):
    """The row a title's page draws, or ``None`` when it has nothing to offer.

    ``tmdb_page`` is the title's TMDB address: its watch page is where a logo
    leads, since TMDB hands over no link into Netflix itself. ``own`` is the
    viewer's link to their own server, already built for them alone.
    """
    country = reference_country(getattr(viewer, "userprofile", None), get_language())
    offers = [
        {**offer, "logo_url": tmdb_poster_url(offer["logo"], size=LOGO_SIZE)}
        for offer in watch_offers(providers, country)
    ]
    if not offers and not own:
        return None
    return {
        "own": own,
        "offers": offers,
        # Every offer was read from TMDB, so a title holding one has a TMDB page.
        "page": f"{tmdb_page}/watch?locale={country}" if tmdb_page else "",
    }
