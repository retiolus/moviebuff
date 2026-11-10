"""Where a reader can watch a film or a series tonight, in their own country.

The services come from TMDB, which has them from JustWatch and requires that
name beside them. They are stored per country at every catalogue refresh (see
:func:`movies.releases.tmdb_providers`), and only for the countries somebody here
reads from. A country a member has just picked has nothing stored until the
title's next refresh, and until then nothing is named for it rather than a guess.
"""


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
