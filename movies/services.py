"""What a movie needs on top of what TMDB hands back from a search."""

from concurrent.futures import ThreadPoolExecutor

import requests
from django.conf import settings
from django.core.cache import cache

from connectors.tmdb_connector import TMDbConnector

# Neither the director of a movie nor the names it was released under change. Caching
# them for a month means a search costs one extra call per unseen result and none at
# all for anything already looked at.
EXTRAS_CACHE_SECONDS = 30 * 24 * 60 * 60
EXTRAS_CACHE_KEY = "tmdb:search-extras:{tmdb_id}"

# Both come back from the same request as the movie itself, so asking for them costs
# nothing beyond the one call.
EXTRAS_SECTIONS = "credits,alternative_titles"

# A popular movie carries dozens of them, one per country it was sold in. Enough to
# recognise the movie under another name, not the whole distribution history.
MAX_ALTERNATIVE_TITLES = 10

# The extras of a page of results are fetched side by side, so the page waits for the
# slowest call rather than for their sum.
MAX_PARALLEL_LOOKUPS = 8


def attach_extras(results):
    """Give each TMDB search result its directors and its other names, in place."""
    extras = extras_for([r["id"] for r in results if r.get("id")])
    for result in results:
        found = extras.get(result.get("id")) or {}
        result["directors"] = found.get("directors", [])
        result["alternative_titles"] = found.get("alternative_titles", [])


def extras_for(tmdb_ids):
    """Map each TMDB movie id to what a search result shows beyond its own title."""
    tmdb_ids = list(dict.fromkeys(tmdb_ids))
    cached = cache.get_many([EXTRAS_CACHE_KEY.format(tmdb_id=i) for i in tmdb_ids])
    found = {
        tmdb_id: cached[EXTRAS_CACHE_KEY.format(tmdb_id=tmdb_id)]
        for tmdb_id in tmdb_ids
        if EXTRAS_CACHE_KEY.format(tmdb_id=tmdb_id) in cached
    }

    missing = [tmdb_id for tmdb_id in tmdb_ids if tmdb_id not in found]
    if not missing:
        return found

    connector = TMDbConnector(api_key=settings.TMDB_API_KEY)
    with ThreadPoolExecutor(max_workers=MAX_PARALLEL_LOOKUPS) as pool:
        fetched = pool.map(lambda i: _fetch_extras(connector, i), missing)

    for tmdb_id, extras in zip(missing, fetched, strict=True):
        # A lookup that failed is not remembered: TMDB being briefly unreachable must
        # not cost this movie its director for a month.
        if extras is None:
            continue
        cache.set(
            EXTRAS_CACHE_KEY.format(tmdb_id=tmdb_id), extras, EXTRAS_CACHE_SECONDS
        )
        found[tmdb_id] = extras
    return found


def _fetch_extras(connector, tmdb_id):
    """Return one movie's directors and other names, or None if TMDB could not be asked."""
    try:
        payload = connector.get_movie_details(tmdb_id, append=EXTRAS_SECTIONS)
    except (requests.RequestException, ValueError):
        # A result whose details are out of reach still names its movie; showing it
        # without a director beats failing the whole search.
        return None
    return {
        "directors": _directors(payload.get("credits") or {}),
        "alternative_titles": _alternative_titles(payload),
    }


def _directors(credits):
    return [
        member.get("name")
        for member in credits.get("crew", [])
        if member.get("job") == "Director" and member.get("name")
    ]


def _alternative_titles(payload):
    """List the other names of a movie, skipping the two the result already shows."""
    seen = {
        (payload.get(field) or "").casefold() for field in ("title", "original_title")
    }
    names = []
    for entry in (payload.get("alternative_titles") or {}).get("titles", []):
        name = (entry.get("title") or "").strip()
        if not name or name.casefold() in seen:
            continue
        seen.add(name.casefold())
        names.append(name)
        if len(names) == MAX_ALTERNATIVE_TITLES:
            break
    return names
