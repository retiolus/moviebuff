"""Where a reader can watch a title in their own country, from TMDB (credit JustWatch).

A country just picked shows nothing until the title's next refresh.
"""

from django.utils.translation import get_language

from movies.utils import tmdb_poster_url

from .countries import reference_country

LOGO_SIZE = "w92"


def watch_offers(providers, country):
    """The services ``country`` can watch on, as ``{"name", "logo", "free"}``.

    A row refreshed before logos were kept holds bare names, all subscriptions.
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

    ``tmdb_page`` is where a logo leads: TMDB gives no link into the service itself.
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
