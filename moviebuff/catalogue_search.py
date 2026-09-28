"""What TMDB answers to a reader's search, read as far as the reader scrolls.

The view used to take the first page TMDB sent — twenty hits, of which a title
with a common name could easily be the twenty-first — and asked for it again at
every screenful, spending the reader's budget and the shared key on an answer
it already had. Here a search is read one TMDB page at a time, only as far as
the screenful being drawn needs, and every page is kept for a while under the
words that asked for it: the next screenful, a reader coming back, and the
next person to look for the same title all cost nothing.

What is kept is TMDB's answer, not a page of ours, so it is shared by everyone
who asks the same thing in the same language and never says anything about
who asked.
"""

from __future__ import annotations

import hashlib
from dataclasses import dataclass, field

from django.conf import settings
from django.core.cache import cache

from connectors.tmdb_connector import TMDbConnector

# The kinds a catalogue search keeps; TMDB's blended search also finds people.
KEPT_KINDS = ("movie", "tv")

# How deep a search is read. TMDB serves twenty hits a page; past a hundred, a
# reader is not looking for a title but scanning a list, and a better word is
# the quicker way to what they want.
MAX_TMDB_PAGES = 5

# How long an answer is kept. Long enough to cover a reader scrolling and coming
# back, short enough that a film announced this morning is found this afternoon.
CACHE_SECONDS = 10 * 60


class OutOfBudget(Exception):
    """This client has no TMDB call left this minute, and the page asked for one."""


def _cache_key(endpoint, query, page, year, language) -> str:
    words = " ".join(query.split()).casefold()
    digest = hashlib.sha256(
        "\x1f".join([endpoint, words, str(page), str(year or ""), language or ""]).encode()
    ).hexdigest()
    return f"search:tmdb:{digest}"


def tmdb_page(endpoint, query, page, *, year=None, language=None, spend) -> dict:
    """Return one page of TMDB's answer, from the cache when anyone asked before.

    ``spend`` is called before asking TMDB and must say whether this client may;
    a page already kept costs nothing and is served whatever it says.
    """
    key = _cache_key(endpoint, query, page, year, language)
    kept = cache.get(key)
    if kept is not None:
        return kept
    if not spend():
        raise OutOfBudget
    answer = TMDbConnector(api_key=settings.TMDB_API_KEY).search_page(
        endpoint, query, page=page, year=year, language=language
    )
    kept = {
        "results": list(answer.get("results") or []),
        "total_pages": int(answer.get("total_pages") or 0),
        "total_results": int(answer.get("total_results") or 0),
    }
    cache.set(key, kept, CACHE_SECONDS)
    return kept


def budget_of(allowed) -> callable:
    """Return a ``spend`` that asks ``allowed`` once per request, however many pages it reads.

    A reader's budget counts searches, not the pages one of them takes: reading
    three TMDB pages to fill the screenful asked for is one search.
    """
    verdict = []

    def spend() -> bool:
        if not verdict:
            verdict.append(bool(allowed()))
        return verdict[0]

    return spend


@dataclass
class Found:
    """The hits read so far, and what is known of how many there are in all."""

    hits: list = field(default_factory=list)
    total: int = 0
    # TMDB holds more than has been read, within the depth a search is read to.
    more: bool = False
    # A page this client could not pay for: the hits stop short of what was asked.
    cut_short: bool = False


def find(query, kind=None, *, wanted, spend, language=None, year=None) -> Found:
    """Read the search until ``wanted`` hits are in hand, or there are no more.

    ``kind`` narrows to one endpoint, whose answer is then tagged with the kind
    it came from so that both paths hand back the same shape. ``total`` is exact
    once the last page has been read, and TMDB's own count until then — which,
    over the blended endpoint, still counts the people this search leaves out.
    """
    endpoint = kind or "multi"
    found = Found()
    page = 1
    while True:
        try:
            answer = tmdb_page(endpoint, query, page, year=year, language=language, spend=spend)
        except OutOfBudget:
            found.cut_short = True
            break
        for hit in answer["results"]:
            if kind:
                hit = {**hit, "media_type": kind}
            if hit.get("media_type") in KEPT_KINDS:
                found.hits.append(hit)
        last = min(answer["total_pages"], MAX_TMDB_PAGES)
        if page >= last:
            found.total = len(found.hits)
            return found
        found.total = max(len(found.hits), min(answer["total_results"], last * 20))
        if len(found.hits) >= wanted:
            found.more = True
            return found
        page += 1
    found.total = len(found.hits)
    return found
