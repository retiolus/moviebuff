"""A person's own page: who they are and everything they worked on, as TMDB lists it.

Most of what somebody made is not in this catalogue, so the filmography is read
from TMDB rather than from the credits kept here: one call for the person, their
credits and the translations of their biography, kept a day per language,
because TMDB names each title in the language it is asked in.
"""

import datetime
import re
from dataclasses import dataclass

import requests
from django.conf import settings
from django.core.cache import cache
from django.urls import reverse

from connectors.tmdb_connector import TMDbConnector
from moviebuff.catalogue_language import translations_from
from moviebuff.shelves import (
    WATCHED,
    WATCHING,
    decade_of,
    shelves_on,
    what_the_reader_made_of,
)
from moviebuff.throttle import log_in_first
from movies.models import Movie
from movies.utils import tmdb_poster_url
from tv.models import TvShow

from .crafts import department_label, department_rank, job_label
from .models import Person

PAGE_TTL = 24 * 60 * 60
PAGE_CACHE_KEY = "people:page:v2:{tmdb_id}:{language}"
PAGE_SECTIONS = "combined_credits,translations"
FAILED_KEY = "people:page-failed:{tmdb_id}"
FAILED_TTL = 10 * 60

# TMDB files talk shows and the news among a person's series: an actor's thirty
# late-night interviews would bury the series they made.
HIDDEN_GENRES = {10763, 10767}

# TMDB's genres, by the numbers a filmography gives them under, named the way
# the catalogue stores them (``Movie.genres``): a genre picked on a person's
# page is spelled as it is on a shelf. TMDB has kept these numbers unchanged
# since it first published them.
GENRES = {
    12: "Adventure",
    14: "Fantasy",
    16: "Animation",
    18: "Drama",
    27: "Horror",
    28: "Action",
    35: "Comedy",
    36: "History",
    37: "Western",
    53: "Thriller",
    80: "Crime",
    99: "Documentary",
    878: "Science Fiction",
    9648: "Mystery",
    10402: "Music",
    10749: "Romance",
    10751: "Family",
    10752: "War",
    10759: "Action & Adventure",
    10762: "Kids",
    10764: "Reality",
    10765: "Sci-Fi & Fantasy",
    10766: "Soap",
    10768: "War & Politics",
    10770: "TV Movie",
}

ACTING = "Acting"

# Playing oneself in a documentary, a making-of or a clip show is an appearance,
# not a part: kept apart, an actor's films are not buried under their interviews.
APPEARANCES = "Appearances"
_APPEARING = re.compile(r"^(self|himself|herself|themselves)\b|\(archive footage\)", re.IGNORECASE)

# A section of a filmography shows this many titles, and folds the rest.
WORKS_SHOWN = 24


@dataclass
class Section:
    """One trade of a filmography, as the cards a member's shelves are drawn with."""

    key: str
    label: str
    works: list[dict]

    @property
    def shown(self) -> list[dict]:
        return self.works[:WORKS_SHOWN]

    @property
    def folded(self) -> list[dict]:
        return self.works[WORKS_SHOWN:]


def cached_page(person, language):
    """Return the person's page as last read in ``language``, or ``None``."""
    if not person.tmdb_id:
        return None
    return cache.get(PAGE_CACHE_KEY.format(tmdb_id=person.tmdb_id, language=language))


def read_page(person, language, *, connector=None):
    """Read the person's page from TMDB, keep it a day, and return it.

    Returns ``None`` when TMDB cannot be reached: the page shows the person
    without their filmography rather than failing. What the answer says of the
    person themself — their name, portrait and trade — is written to the row.
    """
    if not person.tmdb_id:
        return None
    data = _ask(person.tmdb_id, language, connector)
    if data is None:
        return None
    _update_person(person, data)
    return _keep(person.tmdb_id, language, data)


def held_page(person) -> dict:
    """Return the person's page as the credits kept here tell it.

    What a visitor is shown when no member has had the page read lately: a
    visitor sets off no call to TMDB (:func:`moviebuff.throttle.may_reach_out`),
    so the filmography is the titles this server holds, and nothing is said of
    the person beyond their name and portrait. Credits on a season or an episode
    stand for their series, as TMDB's own filmography lists them.
    """
    credits = person.credits.select_related(
        "movie", "show", "season__show", "episode__season__show"
    )
    works = []
    for credit in credits:
        work = _held_work(credit)
        if work is not None:
            works.append(work)
    return {
        "biography": "",
        "birthday": "",
        "deathday": "",
        "place_of_birth": "",
        "imdb_id": "",
        "works": works,
    }


def _held_work(credit) -> dict | None:
    """Describe a credit kept here as :func:`_work` describes one TMDB lists."""
    if credit.movie is not None:
        kind, title, released = "movie", credit.movie, credit.movie.release_date
    else:
        show = credit.show or getattr(credit.season, "show", None)
        if show is None and credit.episode is not None:
            show = credit.episode.season.show
        if show is None:
            return None
        kind, title, released = "tv", show, show.first_air_date
    if not title.tmdb_id:
        return None
    played = credit.role in (credit.Role.CAST, credit.Role.GUEST)
    return {
        "kind": kind,
        "tmdb_id": title.tmdb_id,
        "title": title.display_title,
        "date": released.isoformat() if released else "",
        "poster_path": title.tmdb_poster_path,
        "department": ACTING if played else credit.department or credit.job,
        "character": credit.character if played else "",
        "job": "" if played else credit.job,
        "genres": list(title.genres or ()),
        "votes": title.tmdb_vote_count or 0,
        "vote_average": title.tmdb_vote_average or 0,
    }


def person_from_tmdb(tmdb_id, language, *, connector=None):
    """Read the person TMDB numbers ``tmdb_id`` and return their row, made the first time.

    How somebody found by a search, and never credited on anything here yet,
    gets a page. Their page is read in the same call and kept, so the page this
    leads to costs nothing more. ``None`` when TMDB cannot say who that is.
    """
    data = _ask(tmdb_id, language, connector)
    name = _text(data.get("name"))[:255] if data else ""
    if not name:
        return None
    person, _created = Person.objects.get_or_create(tmdb_id=tmdb_id, defaults={"name": name})
    _update_person(person, data)
    _keep(tmdb_id, language, data)
    return person


def _ask(tmdb_id, language, connector):
    """Ask TMDB about a person, unless it could not answer about them a moment ago.

    Somebody TMDB has dropped, or a TMDB that is down, is not asked again at every
    visit: each one would spend a call, and the reader's budget, on the same no.
    """
    failed = FAILED_KEY.format(tmdb_id=tmdb_id)
    if cache.get(failed):
        return None
    connector = connector or TMDbConnector(api_key=settings.TMDB_API_KEY)
    try:
        return connector.get_person(tmdb_id, append=PAGE_SECTIONS, language=language)
    except (requests.RequestException, ValueError):
        cache.set(failed, True, FAILED_TTL)
        return None


def _keep(tmdb_id, language, data) -> dict:
    page = _page(data)
    cache.set(PAGE_CACHE_KEY.format(tmdb_id=tmdb_id, language=language), page, PAGE_TTL)
    return page


def _page(data) -> dict:
    """Keep what the page shows out of a TMDB answer, in types a cache can hold."""
    english = (translations_from(data, summary_key="biography") or {}).get("en", {})
    credits = data.get("combined_credits") if isinstance(data.get("combined_credits"), dict) else {}
    works = [_work(entry, ACTING) for entry in _listed(credits.get("cast"))]
    works += [_work(entry, entry.get("department")) for entry in _listed(credits.get("crew"))]
    return {
        # Asked in the reader's language, TMDB leaves the biography empty when it
        # has none in it; the English one is a better answer than nothing.
        "biography": _text(data.get("biography")) or english.get("overview", ""),
        "birthday": _text(data.get("birthday")),
        "deathday": _text(data.get("deathday")),
        "place_of_birth": _text(data.get("place_of_birth")),
        "imdb_id": _text(data.get("imdb_id")),
        "works": [work for work in works if work is not None],
    }


def _work(entry, department):
    kind = entry.get("media_type")
    tmdb_id = entry.get("id")
    if kind not in ("movie", "tv") or not isinstance(tmdb_id, int):
        return None
    if kind == "tv" and HIDDEN_GENRES.intersection(entry.get("genre_ids") or ()):
        return None
    title = _text(entry.get("title") if kind == "movie" else entry.get("name"))
    if not title:
        return None
    return {
        "kind": kind,
        "tmdb_id": tmdb_id,
        "title": title,
        "date": _text(
            entry.get("release_date") if kind == "movie" else entry.get("first_air_date")
        ),
        "poster_path": _text(entry.get("poster_path")),
        "department": _text(department) or ACTING,
        "character": _text(entry.get("character")),
        "job": _text(entry.get("job")),
        "genres": [GENRES[g] for g in entry.get("genre_ids") or () if g in GENRES],
        "votes": _number(entry.get("vote_count")),
        "vote_average": _number(entry.get("vote_average")),
    }


def _update_person(person, data) -> None:
    fresh = {
        "name": _text(data.get("name"))[:255] or person.name,
        "tmdb_profile_path": _text(data.get("profile_path")),
        "known_for_department": _text(data.get("known_for_department"))[:40]
        or person.known_for_department,
    }
    changed = [key for key, value in fresh.items() if getattr(person, key) != value]
    if changed:
        for key in changed:
            setattr(person, key, fresh[key])
        person.save(update_fields=[*changed, "updated_at"])


def seen_by(reader, cards) -> dict:
    """Mark on each card what ``reader`` made of it, and map each title to it.

    Over the poster, seen or under way; for ordering, the grade they gave and
    when they last saw it, which only a title this server holds can have. Keyed
    ``(kind, tmdb_id)``, a title counted once however many trades it is under.
    """
    on = shelves_on(reader, cards)
    local = {
        ("movie", tmdb_id): pk
        for tmdb_id, pk in Movie.objects.filter(
            tmdb_id__in=[c["tmdb_id"] for c in cards if c["kind"] == "movie"]
        ).values_list("tmdb_id", "pk")
    } | {
        ("tv", tmdb_id): pk
        for tmdb_id, pk in TvShow.objects.filter(
            tmdb_id__in=[c["tmdb_id"] for c in cards if c["kind"] == "tv"]
        ).values_list("tmdb_id", "pk")
    }
    seen, graded = what_the_reader_made_of(
        reader,
        [pk for (kind, _tmdb), pk in local.items() if kind == "movie"],
        [pk for (kind, _tmdb), pk in local.items() if kind == "tv"],
    )
    titles = {}
    for card in cards:
        title = (card["kind"], card["tmdb_id"])
        shelves = on.get(title, set())
        card["shelf"] = WATCHED if WATCHED in shelves else WATCHING if WATCHING in shelves else ""
        held = (card["kind"], local.get(title))
        card["held"] = title in local
        card["seen"] = seen.get(held)
        card["rating"] = graded.get(held)
        titles[title] = card["shelf"]
    return titles


def sign_in_to_open(cards) -> None:
    """Send a visitor who opens a title this server does not hold to sign in first.

    Opening one catalogues it, a call to TMDB a visitor may not set off
    (:func:`moviebuff.throttle.may_reach_out`), and a crawler is told not to
    follow the link at all. Reads ``held``, which :func:`seen_by` writes.
    """
    for card in cards:
        if not card.get("held"):
            card["href"] = log_in_first(card["href"])
            card["rel"] = "nofollow"


def sections_of(page, known_for="") -> list[Section]:
    """Sort a page's works into one section per trade, the person's own first.

    A title they did two jobs on sits once in each section, and once per section
    however many times TMDB lists it there.
    """
    grouped: dict[str, dict[tuple[str, int], dict]] = {}
    roles: dict[tuple[str, str, int], list[str]] = {}
    for entry in page.get("works", []):
        department = entry["department"]
        if department == ACTING and _APPEARING.search(entry["character"]):
            department = APPEARANCES
        key = (entry["kind"], entry["tmdb_id"])
        cards = grouped.setdefault(department, {})
        if key not in cards:
            cards[key] = _card(entry)
        played = department in (ACTING, APPEARANCES)
        role = entry["character"] if played else job_label(entry["job"])
        said = roles.setdefault((department, *key), [])
        if role and role not in said:
            said.append(role)
    for department, cards in grouped.items():
        # Under "Directing", "Directing" under every poster says nothing.
        said_by_the_heading = department_label(department)
        for key, card in cards.items():
            card["caption"] = " / ".join(
                role for role in roles[(department, *key)] if role != said_by_the_heading
            )
    sections = [
        Section(
            key=department,
            label=department_label(department),
            works=list(cards.values()),
        )
        for department, cards in grouped.items()
    ]
    sections.sort(
        key=lambda section: (
            section.key == APPEARANCES,
            section.key != known_for,
            -len(section.works),
            department_rank(section.key),
        )
    )
    return sections


def _card(entry) -> dict:
    """Describe a title of the filmography in the shape a shelf's grid draws.

    The same keys as :func:`moviebuff.shelves.movie_card`, so it is drawn by the
    same template; the address catalogues the title the first time it is opened,
    as a search result's does.
    """
    kind, tmdb_id = entry["kind"], entry["tmdb_id"]
    released = _date(entry["date"])
    return {
        "kind": kind,
        "key": f"{kind}-tmdb-{tmdb_id}",
        "tmdb_id": tmdb_id,
        "href": reverse(
            "tv_tmdb_redirect" if kind == "tv" else "handle_movie_redirect", args=[tmdb_id]
        ),
        "poster_url": tmdb_poster_url(entry["poster_path"], size="w185"),
        "title": entry["title"],
        "year": entry["date"][:4],
        "released": released,
        "decade": decade_of(released),
        "genres": entry["genres"],
        "votes": entry["votes"],
        # A grade nobody gave is no grade: TMDB says 0 for a title with no votes.
        "tmdb_rating": entry["vote_average"] if entry["votes"] else None,
        # What the reader made of it, filled in for the titles held here.
        "rating": None,
        "seen": None,
        "caption": "",
        "shelf": "",
    }


def _date(text):
    try:
        return datetime.date.fromisoformat(text)
    except ValueError:
        return None


def _listed(value) -> list[dict]:
    return [entry for entry in value if isinstance(entry, dict)] if isinstance(value, list) else []


def _number(value):
    return value if isinstance(value, int | float) and not isinstance(value, bool) else None


def _text(value) -> str:
    return value.strip() if isinstance(value, str) else ""
