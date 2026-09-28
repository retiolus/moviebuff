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
import re
from dataclasses import dataclass, field
from datetime import date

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


# The earliest year a film can be looked for by, and how far ahead of this one:
# a date is announced before the film is shot. A number outside that range is a
# title — "Blade Runner 2049", "1917" said alone — not a year.
EARLIEST_YEAR = 1870
YEARS_AHEAD = 5

_TRAILING_YEAR = re.compile(r"^(?P<words>.*\S)\s+\(?(?P<year>\d{4})\)?$")


def split_year(query) -> tuple[str, int | None]:
    """Return the words of a query and the year it ends on, if it ends on one.

    "dune 2021" and "dune (2021)" are a title and when it came out: TMDB, asked
    for those words as a title, finds nothing. A year alone is left as it is,
    since it may well be the title.
    """
    match = _TRAILING_YEAR.match(query.strip())
    if not match:
        return query, None
    year = int(match["year"])
    if not EARLIEST_YEAR <= year <= date.today().year + YEARS_AHEAD:
        return query, None
    return match["words"], year


@dataclass(frozen=True)
class _Stream:
    """One endpoint asked one question, read a page at a time."""

    endpoint: str
    query: str
    year: int | None = None


def _streams(query, kind) -> list[_Stream]:
    """Say which questions answer a search, in the order their hits are shown.

    A query ending on a year is first asked as the title it names, narrowed to
    that year — over the films and the series endpoints, since the blended one
    takes no year — and then as it was typed, because the number may belong to
    the title ("Wonder Woman 1984"). Whatever both find is shown once.
    """
    typed = _Stream(kind or "multi", query)
    words, year = split_year(query)
    if year is None:
        return [typed]
    kinds = [kind] if kind else list(KEPT_KINDS)
    return [*(_Stream(k, words, year) for k in kinds), typed]


def find(query, kind=None, *, wanted, spend, language=None) -> Found:
    """Read the search until ``wanted`` hits are in hand, or there are no more.

    A narrowed endpoint's hits are tagged with the kind they came from, so that
    every path hands back the same shape. ``total`` is exact once everything
    within reach has been read, and TMDB's own counts until then — which, over
    the blended endpoint, still count the people this search leaves out.
    """
    found = Found()
    seen = set()
    counted = 0
    streams = _streams(query, kind)
    for index, stream in enumerate(streams):
        page = 1
        while True:
            try:
                answer = tmdb_page(
                    stream.endpoint,
                    stream.query,
                    page,
                    year=stream.year,
                    language=language,
                    spend=spend,
                )
            except OutOfBudget:
                found.cut_short = True
                found.total = len(found.hits)
                return found
            for hit in answer["results"]:
                if stream.endpoint != "multi":
                    hit = {**hit, "media_type": stream.endpoint}
                key = (hit.get("media_type"), hit.get("id"))
                if key[0] in KEPT_KINDS and key not in seen:
                    seen.add(key)
                    found.hits.append(hit)
            last = min(answer["total_pages"], MAX_TMDB_PAGES)
            exhausted = page >= last
            if exhausted:
                counted = len(found.hits)
            estimate = counted + min(answer["total_results"], last * 20)
            found.total = max(len(found.hits), estimate if not exhausted else counted)
            if len(found.hits) >= wanted and not (exhausted and index == len(streams) - 1):
                found.more = True
                return found
            if exhausted:
                break
            page += 1
    found.total = len(found.hits)
    return found
