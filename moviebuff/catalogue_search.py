"""What TMDB answers to a reader's search, read a page at a time and kept under the words asked.

The cache holds TMDB's answer, shared by everyone asking the same thing in the same language.
"""

from __future__ import annotations

import hashlib
import re
import unicodedata
from dataclasses import dataclass, field
from datetime import date

from django.conf import settings
from django.core.cache import cache
from django.db.models import BooleanField, Case, Count, F, Q, When

from connectors.tmdb_connector import TMDbConnector
from moviebuff.catalogue_language import spoken
from movies.models import Movie
from people.models import Person
from tv.models import TvShow

KEPT_KINDS = ("movie", "tv")

# The people who make films and series, asked of their own endpoint.
PEOPLE = "person"

# TMDB serves twenty hits a page; past a hundred a reader is scanning, not looking for a title.
MAX_TMDB_PAGES = 5

HELD_READ = MAX_TMDB_PAGES * 20

# Long enough to cover a reader scrolling back, short enough to find a film announced this morning.
CACHE_SECONDS = 10 * 60


class OutOfBudget(Exception):
    """This client has no TMDB call left this minute."""


def _cache_key(endpoint, query, page, year, language) -> str:
    words = " ".join(query.split()).casefold()
    digest = hashlib.sha256(
        "\x1f".join([endpoint, words, str(page), str(year or ""), language or ""]).encode()
    ).hexdigest()
    return f"search:tmdb:{digest}"


def tmdb_page(endpoint, query, page, *, year=None, language=None, spend) -> dict:
    """Return one page of TMDB's answer, from the cache when anyone asked before.

    ``spend`` must say whether this client may ask; a page already kept costs nothing.
    """
    key = _cache_key(endpoint, query, page, year, language)
    kept = cache.get(key)
    if kept is not None:
        return kept
    if not spend():
        raise OutOfBudget
    # Kept with its adult titles, so one answer serves every reader: :func:`find` drops them.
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
    """Return a ``spend`` that asks ``allowed`` once per request, however many pages it reads."""
    verdict = []

    def spend() -> bool:
        if not verdict:
            verdict.append(bool(allowed()))
        return verdict[0]

    return spend


@dataclass
class Found:
    """The hits read so far, and whether there are more within reach.
    No count of the unread is kept: TMDB's ``total_results`` includes people.
    """

    hits: list = field(default_factory=list)
    # TMDB holds more than was read, within the search depth.
    more: bool = False
    # A page this client could not pay for: the hits stop short.
    cut_short: bool = False


# A date is announced before the film is shot; a number outside this range is a title ("1917"), not
# a year.
EARLIEST_YEAR = 1870
YEARS_AHEAD = 5

_TRAILING_YEAR = re.compile(r"^(?P<words>.*\S)\s+\(?(?P<year>\d{4})\)?$")


def split_year(query) -> tuple[str, int | None]:
    """Return the words of a query and the year it ends on, if any ("dune 2021" finds nothing)."""
    match = _TRAILING_YEAR.match(query.strip())
    if not match:
        return query, None
    year = int(match["year"])
    if not EARLIEST_YEAR <= year <= date.today().year + YEARS_AHEAD:
        return query, None
    return match["words"], year


@dataclass(frozen=True)
class _Stream:
    """One question asked of one or more endpoints and read a round at a time, merged by popularity.

    A round is the same page of every endpoint, so a hit never moves between screenfuls.
    """

    endpoints: tuple[str, ...]
    query: str
    year: int | None = None


def _streams(query, kind) -> list[_Stream]:
    """Say which questions answer a search, in the order their hits are shown.

    Films and series are asked apart: the blended endpoint also answers with people.
    """
    endpoints = (kind,) if kind else KEPT_KINDS
    typed = _Stream(endpoints, query)
    words, year = split_year(query)
    # Nobody is looked up by the year they worked in.
    if year is None or kind == PEOPLE:
        return [typed]
    return [_Stream(endpoints, words, year), typed]


def find(query, kind=None, *, wanted, spend, language=None, adult=False) -> Found:
    """Read the search until ``wanted`` hits are in hand, or no more; ``adult`` keeps those."""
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
                this_round += [
                    {**hit, "media_type": endpoint}
                    for hit in answer["results"]
                    if adult or not hit.get("adult")
                ]
                if page >= min(answer["total_pages"], MAX_TMDB_PAGES):
                    open_endpoints.remove(endpoint)
            # Sorted is stable: equally popular hits keep TMDB's order.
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


def find_here(query, kind=None, *, hidden=()) -> Found:
    """Find what this server holds that the words name, as :func:`find` hands it.
    Only names are matched, and only titles with a TMDB number, since a hit opens by it.
    """
    if kind == PEOPLE:
        return Found(hits=[{**person, "media_type": PEOPLE} for person in people_here(query)])
    hits, seen = [], set()
    for stream in _streams(query, kind):
        words = " ".join(stream.query.split())
        if not words:
            continue
        found = []
        if "movie" in stream.endpoints:
            films = _named(_kept(Movie, hidden), words)
            if stream.year is not None:
                films = films.filter(release_date__year=stream.year)
            found += [_film_hit(movie) for movie in _named_first(films, words)]
        if "tv" in stream.endpoints:
            shows = _named(_kept(TvShow, hidden), words)
            if stream.year is not None:
                shows = shows.filter(first_air_date__year=stream.year)
            found += [_show_hit(show) for show in _named_first(shows, words)]
        for hit in sorted(found, key=lambda hit: (not hit["exact"], -popularity(hit))):
            if (hit["media_type"], hit["id"]) not in seen:
                seen.add((hit["media_type"], hit["id"]))
                hits.append(hit)
    return Found(hits=hits[:HELD_READ])


def people_here(query) -> list[dict]:
    """The people this server holds whose name holds the words, in TMDB's shape."""
    words = " ".join(query.split())
    if not words:
        return []
    people = (
        Person.objects.exclude(tmdb_id=None)
        .filter(name__icontains=words)
        .annotate(credited=Count("credits"))
        .order_by("-credited", "name")[:RANKED_WINDOW]
    )
    return [
        {
            "id": person.tmdb_id,
            "name": person.name,
            "profile_path": person.tmdb_profile_path,
            "known_for_department": person.known_for_department,
            "known_for": [],
            "popularity": person.credited,
        }
        for person in people
    ]


def _kept(model, hidden):
    titles = model.objects.exclude(tmdb_id=None)
    return titles.exclude(sensitive_categories__has_any_keys=hidden) if hidden else titles


def _named(titles, words):
    names = Q(title__icontains=words) | Q(original_title__icontains=words)
    for language in spoken():
        names |= Q(**{f"translations__{language}__title__icontains": words})
    return titles.filter(names)


def _named_first(titles, words):
    return titles.annotate(
        exact=Case(
            When(Q(title__iexact=words) | Q(original_title__iexact=words), then=True),
            default=False,
            output_field=BooleanField(),
        )
    ).order_by("-exact", F("tmdb_vote_count").desc(nulls_last=True), "title")[:HELD_READ]


def _film_hit(movie) -> dict:
    return {
        "media_type": "movie",
        "id": movie.tmdb_id,
        "title": movie.display_title,
        "original_title": movie.original_title,
        "release_date": movie.release_date.isoformat() if movie.release_date else "",
        "overview": movie.display_overview,
        "poster_path": movie.tmdb_poster_path,
        "popularity": movie.tmdb_vote_count or 0,
        "exact": movie.exact,
    }


def _show_hit(show) -> dict:
    return {
        "media_type": "tv",
        "id": show.tmdb_id,
        "name": show.display_title,
        "original_name": show.original_title,
        "first_air_date": show.first_air_date.isoformat() if show.first_air_date else "",
        "overview": show.display_overview,
        "poster_path": show.tmdb_poster_path,
        "popularity": show.tmdb_vote_count or 0,
        "exact": show.exact,
    }


# TMDB's first page is always the same twenty, so reordering it never moves a hit between
# screenfuls.
RANKED_WINDOW = 20


def _plain(text) -> str:
    letters = unicodedata.normalize("NFKD", text or "")
    letters = "".join(ch for ch in letters if not unicodedata.combining(ch)).casefold()
    return " ".join("".join(ch if ch.isalnum() else " " for ch in letters).split())


def _names(hit) -> list[str]:
    names = (hit.get("title"), hit.get("original_title"), hit.get("name"), hit.get("original_name"))
    return [_plain(name) for name in names if name]


# Popularity needed, against the window's best, to outrank TMDB's order: else an obscure short
# called "Amélie" wins.
RAISED_POPULARITY_SHARE = 0.1


def rank(hits, query, held=frozenset()) -> list:
    """Put first the hits the words most plainly name, within TMDB's first page.
    A prefix match is not raised: TMDB weighs it, and in French knows names this search does not.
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
    """Whether every word typed begins a word of the person's name ("brad pi" is Brad Pitt)."""
    words = _plain(query).split()
    names = " ".join(_names(hit)).split()
    return bool(words) and all(any(name.startswith(word) for name in names) for word in words)


def popularity(hit) -> float:
    try:
        return float(hit.get("popularity") or 0)
    except (TypeError, ValueError):
        return 0.0
