"""What a film needs on top of what TMDB hands back from a search."""

from concurrent.futures import ThreadPoolExecutor

import requests
from django.conf import settings
from django.core.cache import cache

from connectors.tmdb_connector import TMDbConnector

# Who directed a film does not change. Caching it for a month means a search costs one
# extra call per unseen result and none at all for anything already looked at.
DIRECTORS_CACHE_SECONDS = 30 * 24 * 60 * 60
DIRECTORS_CACHE_KEY = "tmdb:directors:{tmdb_id}"

# The credits of a page of results are fetched side by side, so the page waits for the
# slowest call rather than for their sum.
MAX_PARALLEL_LOOKUPS = 8


def attach_directors(results):
    """Name the directors of each TMDB search result, in place."""
    directors = directors_for([r["id"] for r in results if r.get("id")])
    for result in results:
        result["directors"] = directors.get(result.get("id"), [])


def directors_for(tmdb_ids):
    """Map each TMDB film id to the names of the people credited as its directors."""
    tmdb_ids = list(dict.fromkeys(tmdb_ids))
    cached = cache.get_many([DIRECTORS_CACHE_KEY.format(tmdb_id=i) for i in tmdb_ids])
    found = {
        tmdb_id: cached[DIRECTORS_CACHE_KEY.format(tmdb_id=tmdb_id)]
        for tmdb_id in tmdb_ids
        if DIRECTORS_CACHE_KEY.format(tmdb_id=tmdb_id) in cached
    }

    missing = [tmdb_id for tmdb_id in tmdb_ids if tmdb_id not in found]
    if not missing:
        return found

    connector = TMDbConnector(api_key=settings.TMDB_API_KEY)
    with ThreadPoolExecutor(max_workers=MAX_PARALLEL_LOOKUPS) as pool:
        fetched = pool.map(lambda i: _fetch_directors(connector, i), missing)

    for tmdb_id, names in zip(missing, fetched, strict=True):
        # A lookup that failed is not remembered: TMDB being briefly unreachable must
        # not cost this film its director for a month.
        if names is None:
            continue
        cache.set(
            DIRECTORS_CACHE_KEY.format(tmdb_id=tmdb_id), names, DIRECTORS_CACHE_SECONDS
        )
        found[tmdb_id] = names
    return found


def _fetch_directors(connector, tmdb_id):
    """Return the directors of one film, or None if TMDB could not be asked."""
    try:
        credits = connector.get_movie_credits(tmdb_id)
    except (requests.RequestException, ValueError):
        # A result whose credits are out of reach still names its film; showing it
        # without a director beats failing the whole search.
        return None
    return [
        member.get("name")
        for member in credits.get("crew", [])
        if member.get("job") == "Director" and member.get("name")
    ]
