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
import unicodedata
from dataclasses import dataclass, field
from datetime import date

from django.conf import settings
from django.core.cache import cache

from connectors.tmdb_connector import TMDbConnector

# The kinds a catalogue search keeps; TMDB's blended search also finds people.
KEPT_KINDS = ("movie", "tv")

# The people who make films and series, asked of their own endpoint: a search
# narrowed to them, and the few whose name the words are, shown above titles.
PEOPLE = "person"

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
    """The hits read so far, and whether there are more within reach.

    No count of what has not been read is kept. TMDB's own ``total_results``
    counts the people the blended search leaves out, and they can be most of
    it: "amelie" was 820 answers there, 15 of them titles within reach, and the
    page announced a hundred results while showing fifteen.
    """

    hits: list = field(default_factory=list)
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
    """One question, asked of one or more endpoints and read a round at a time.

    A round is the same page of every endpoint the stream asks, merged by
    popularity: page 1 of the films and page 1 of the series, then both page
    2s. Each round is always the same for the same words, so a hit never moves
    from one screenful to another as the reader scrolls on.
    """

    endpoints: tuple[str, ...]
    query: str
    year: int | None = None


def _streams(query, kind) -> list[_Stream]:
    """Say which questions answer a search, in the order their hits are shown.

    An unnarrowed search asks the films and the series endpoints apart rather
    than the blended one: the blended one also answers with people, which this
    search leaves out, and they could be most of what it read — "amelie" was
    fifteen titles in a hundred answers. Asked apart, every answer is a title.

    A query ending on a year is first asked as the title it names, narrowed to
    that year, and then as it was typed, because the number may belong to the
    title ("Wonder Woman 1984"). Whatever both find is shown once.
    """
    endpoints = (kind,) if kind else KEPT_KINDS
    typed = _Stream(endpoints, query)
    words, year = split_year(query)
    # Nobody is looked up by the year they worked in.
    if year is None or kind == PEOPLE:
        return [typed]
    return [_Stream(endpoints, words, year), typed]


def find(query, kind=None, *, wanted, spend, language=None) -> Found:
    """Read the search until ``wanted`` hits are in hand, or there are no more.

    Each hit is tagged with the kind of the endpoint it came from, so that
    every path hands back the same shape.
    """
    found = Found()
    seen = set()
    streams = _streams(query, kind)
    for index, stream in enumerate(streams):
        last_round = index == len(streams) - 1
        page = 1
        open_endpoints = list(stream.endpoints)
        while open_endpoints:
            this_round = []
            for endpoint in list(open_endpoints):
                try:
                    answer = tmdb_page(
                        endpoint,
                        stream.query,
                        page,
                        year=stream.year,
                        language=language,
                        spend=spend,
                    )
                except OutOfBudget:
                    found.cut_short = True
                    return found
                this_round += [{**hit, "media_type": endpoint} for hit in answer["results"]]
                if page >= min(answer["total_pages"], MAX_TMDB_PAGES):
                    open_endpoints.remove(endpoint)
            # Sorted is stable: hits as popular as each other keep TMDB's order.
            for hit in sorted(this_round, key=popularity, reverse=True):
                key = (hit["media_type"], hit.get("id"))
                if key not in seen:
                    seen.add(key)
                    found.hits.append(hit)
            if len(found.hits) >= wanted and (open_endpoints or not last_round):
                found.more = True
                return found
            page += 1
    return found


# How much of a search is put in an order of our own: TMDB's first page, which
# is always the same twenty for the same words, so reordering it never moves a
# hit from one screenful to another as the reader scrolls.
RANKED_WINDOW = 20


def _plain(text) -> str:
    """Return a title as it is typed from memory: no accents, case or punctuation."""
    letters = unicodedata.normalize("NFKD", text or "")
    letters = "".join(ch for ch in letters if not unicodedata.combining(ch)).casefold()
    return " ".join("".join(ch if ch.isalnum() else " " for ch in letters).split())


def _names(hit) -> list[str]:
    names = (hit.get("title"), hit.get("original_title"), hit.get("name"), hit.get("original_name"))
    return [_plain(name) for name in names if name]


# How popular a hit must be, against the most popular of the window, to be put
# ahead of TMDB's order for matching the words. Without it the one obscure short
# called exactly "Amélie" went ahead of the film everybody means by it.
RAISED_POPULARITY_SHARE = 0.1


def rank(hits, query, held=frozenset()) -> list:
    """Put first the hits the words most plainly name, within TMDB's first page.

    TMDB orders by popularity, so a word that is a whole title can come after
    films that merely contain it, and "amelie" put a film about a mountain
    fourth. A title that is the words — if popular enough to be what the reader
    means — then one already in this server's catalogue, somebody here having
    opened it, go first; TMDB's order settles the rest. ``held`` holds
    ``(kind, tmdb_id)`` pairs.

    A title merely starting with the words is not raised: TMDB already weighs
    that, and knows names this search does not see — asked in French, it gives
    no English title, so raising prefixes put "Amélie et la métaphysique des
    tubes" ahead of the film everybody means by "amelie".
    """
    words = _plain(split_year(query)[0])
    window = list(hits[:RANKED_WINDOW])
    if not words or not window:
        return list(hits)
    floor = RAISED_POPULARITY_SHARE * max(popularity(hit) for hit in window)

    def standing(hit):
        names = _names(hit)
        weighty = popularity(hit) >= floor
        return (
            not (weighty and words in names),
            (hit.get("media_type"), hit.get("id")) not in held,
        )

    return sorted(window, key=standing) + list(hits[RANKED_WINDOW:])


def names_the_person(hit, query) -> bool:
    """Whether every word typed begins a word of the person's name.

    TMDB answers a name with whoever it finds anything about, and "dune" is
    somebody's nickname: a person shown above the titles has to be who the
    words plainly name, "brad pi" being Brad Pitt typed halfway.
    """
    words = _plain(query).split()
    names = " ".join(_names(hit)).split()
    return bool(words) and all(any(name.startswith(word) for name in names) for word in words)


def popularity(hit) -> float:
    try:
        return float(hit.get("popularity") or 0)
    except (TypeError, ValueError):
        return 0.0
