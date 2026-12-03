"""A movie's catalogue record: TMDB refresh, external ids, merging, search extras, ratings."""

import logging
import time
from concurrent.futures import ThreadPoolExecutor

import requests
from django.conf import settings
from django.core.cache import cache
from django.db import IntegrityError, transaction
from django.dispatch import Signal

from connections import browse
from connectors.tmdb_connector import TMDbConnector
from moviebuff.catalogue_language import translations_from
from moviebuff.catalogues import SOURCE_PEER, outranks
from moviebuff.countries import served_countries
from moviebuff.facts import tmdb_countries, tmdb_names
from moviebuff.ratings import (
    CACHE_TTL,
    MISS_TTL,
    may_fetch,
    movie_badges,
    movie_cache_key,
    movie_links,
    tmdb_badge,
    tmdb_movie_url,
)
from moviebuff.sensitive import DEFAULTS, categories_in
from moviebuff.where_to_watch import where_to_watch

from .models import (
    CANONICAL_PROVIDERS,
    CatalogueSettings,
    Movie,
    MovieExternalId,
)
from .releases import first_shown, home_releases, store_providers, store_releases

logger = logging.getLogger(__name__)

CATALOGUE_TTL = 24 * 60 * 60

# Ride along on the one call: release dates (the only place TMDB says when a film reached
# streaming or disc), watch providers, translations, the credits (:data:`movie_read`), and the
# keywords that tell an ecchi or softcore film TMDB's ``adult`` flag misses.
DETAIL_SECTIONS = "release_dates,watch/providers,translations,credits,keywords"

# Sent once a film has been read from TMDB, with ``movie`` and the ``payload``: for apps this one
# cannot import without a cycle.
movie_read = Signal()


def remember_external_id(movie, provider, value, *, source=SOURCE_PEER):
    """Record that ``provider``/``value`` names ``movie``, idempotently.

    The better-placed ``source`` wins (``catalogues.outranks``); a repointed id merges nothing.
    """
    if not provider or value in (None, ""):
        return None
    if provider in CANONICAL_PROVIDERS:
        raise ValueError(f"{provider!r} is a canonical anchor, not a secondary id")
    value = str(value)
    if _contradicts_a_better_source(movie, provider, value, source):
        return None
    external = MovieExternalId.objects.filter(provider=provider, value=value).first()
    if external is not None:
        return _settle_external_id(external, movie, source)
    try:
        with transaction.atomic():
            return MovieExternalId.objects.create(
                movie=movie, provider=provider, value=value, source=source
            )
    except IntegrityError:
        # Another writer filed the same id between read and insert; the savepoint keeps the
        # transaction usable.
        external = MovieExternalId.objects.filter(provider=provider, value=value).first()
        if external is None:
            raise
        return _settle_external_id(external, movie, source)


def _contradicts_a_better_source(movie, provider, value, source):
    """Say whether this film is already given a different id there, on better word.

    Checks the claim, not only the row: ``mal:99`` for a film numbered ``mal:43`` contradicts us.
    """
    held = (
        MovieExternalId.objects.filter(movie=movie, provider=provider).exclude(value=value).first()
    )
    return held is not None and outranks(held.source, source)


def _settle_external_id(external, movie, source):
    if external.movie_id == movie.pk:
        # The same pairing said again: hold it on the better source, so a later disagreement has
        # more to beat.
        if outranks(source, external.source):
            external.source = source
            external.save(update_fields=["source"])
        return external
    if not outranks(source, external.source):
        return external
    external.movie = movie
    external.source = source
    external.save(update_fields=["movie", "source"])
    return external


def catalogue_movie(tmdb_id, *, data=None, connector=None):
    """Return the film TMDB numbers ``tmdb_id``, cataloguing it the first time.

    ``data`` is a payload in hand (a search result), sparing the call. ``None`` if unreachable.
    """
    movie = Movie.objects.filter(tmdb_id=tmdb_id).first()
    if movie is not None:
        return movie
    if data is None:
        connector = connector or TMDbConnector(api_key=settings.TMDB_API_KEY)
        try:
            # With its keywords, in the same call: they say which kind of sensitive title it is.
            data = connector.get_movie_details(tmdb_id, append="keywords")
        except (requests.RequestException, ValueError):
            return None
    # Keyed on the id TMDB answers with (it retires ids by pointing at the film that kept them);
    # get_or_create so two callers land on one row. An announced film stores empty text.
    movie, created = Movie.objects.get_or_create(
        tmdb_id=data.get("id") or tmdb_id,
        defaults={
            "title": data.get("title") or "",
            "overview": data.get("overview") or "",
            "release_date": data.get("release_date") or None,
            "tmdb_poster_path": data.get("poster_path") or "",
            # Kept when the details carry it (a search result does not): the next import finds the
            # film by it.
            "imdb_id": data.get("imdb_id") or "",
            "sensitive_categories": categories_in(data),
        },
    )
    if created:
        # TMDB dates are strings and get_or_create returns what it was given.
        movie.refresh_from_db()
    return movie


def read_whole(movie, *, connector=None):
    """Read a film from TMDB if nothing ever did: one catalogued from a search result knows no
    length, genres, countries, people or kind, which a member's year is drawn from.
    """
    if movie.last_updated is not None:
        return movie
    try:
        return refresh_movie(movie, connector=connector)
    except Exception:  # noqa: BLE001 - a fuller record never stops what logs the film
        logger.exception("Film %s could not be read whole", movie.pk)
        return movie


def refresh_movie(movie, *, connector=None, force=False):
    """Bring a film's record up to date when it is missing something or stale.

    A refresh that times out leaves what is known. ``force`` is for the calendar warmer.
    """
    if not movie.tmdb_id or (not force and not _needs_refresh(movie)):
        return movie
    connector = connector or TMDbConnector(api_key=settings.TMDB_API_KEY)
    try:
        data = connector.get_movie_details(movie.tmdb_id, append=DETAIL_SECTIONS)
    except (requests.RequestException, ValueError):
        return movie
    _apply_details(movie, data)
    movie.save()
    countries = served_countries()
    store_releases(movie, data.get("release_dates"), countries)
    store_providers(movie, data, countries)
    movie_read.send(sender=Movie, movie=movie, payload=data)
    # TMDB sends dates as strings and numbers as floats: reload so the template gets the model's
    # types.
    movie.refresh_from_db()
    return movie


def _needs_refresh(movie):
    """Whether the film was never read whole from TMDB, or was read too long ago.

    A field empty after a read is one TMDB has nothing for: asking again costs a call per visit.
    """
    return (
        # A film held before translations were kept fills them in the next time its page opens.
        movie.translations is None
        or movie.last_updated is None
        or int(time.time()) - movie.last_updated > CATALOGUE_TTL
    )


def _kept(value, current):
    """Return what TMDB sent, or what is stored when it sent nothing.

    The columns take no NULL: both an absent key and a null from TMDB mean "leave it alone".
    """
    if value is not None:
        return value
    return current if current is not None else ""


def _apply_details(movie, data):
    movie.title = data.get("title") or movie.title
    movie.original_title = data.get("original_title") or movie.original_title
    movie.overview = data.get("overview") or movie.overview
    # TMDB sends an empty string for no release date: keep what is known.
    movie.release_date = data.get("release_date") or movie.release_date
    movie.status = data.get("status") or movie.status
    movie.original_language = _kept(data.get("original_language"), movie.original_language)
    movie.budget = _kept(data.get("budget"), movie.budget)
    movie.revenue = data.get("revenue", movie.revenue)
    movie.runtime = _kept(data.get("runtime"), movie.runtime)
    movie.production_countries = tmdb_countries(data.get("production_countries"))
    movie.studios = tmdb_names(data.get("production_companies"))
    movie.genres = tmdb_names(data.get("genres"))
    movie.tmdb_vote_average = data.get("vote_average", movie.tmdb_vote_average)
    movie.tmdb_vote_count = data.get("vote_count", movie.tmdb_vote_count)
    movie.imdb_id = _kept(data.get("imdb_id"), movie.imdb_id)
    kinds = categories_in(data)
    if kinds is not None:
        movie.sensitive_categories = kinds
    # TMDB sends a null poster for an announced film: the column holds text, so keep an empty path.
    movie.tmdb_poster_path = data.get("poster_path") or movie.tmdb_poster_path
    digital, physical = home_releases(data.get("release_dates"))
    movie.digital_release_date = digital or movie.digital_release_date
    movie.physical_release_date = physical or movie.physical_release_date
    movie.first_shown_date = first_shown(data.get("release_dates")) or movie.first_shown_date
    # Asked for on every refresh: an answer without them is {} and not null, or the film is asked
    # every visit.
    translations = translations_from(data)
    if translations is not None:
        movie.translations = translations
    elif movie.translations is None:
        movie.translations = {}
    movie.last_updated = int(time.time())


# Neither directors nor release names change: cached a month, a search costs one extra call per
# unseen result.
EXTRAS_CACHE_SECONDS = 30 * 24 * 60 * 60
EXTRAS_CACHE_KEY = "tmdb:search-extras:{tmdb_id}"

EXTRAS_SECTIONS = "credits,alternative_titles"

# A popular movie carries dozens, one per country sold in: enough to recognise it, not the history.
MAX_ALTERNATIVE_TITLES = 10

MAX_PARALLEL_LOOKUPS = 8


def attach_extras(results):
    extras = extras_for([r["id"] for r in results if r.get("id")])
    for result in results:
        found = extras.get(result.get("id")) or {}
        result["directors"] = found.get("directors", [])
        result["alternative_titles"] = found.get("alternative_titles", [])


def extras_for(tmdb_ids):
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
        # A failed lookup is not remembered: a brief TMDB outage must not cost the director for a
        # month.
        if extras is None:
            continue
        cache.set(EXTRAS_CACHE_KEY.format(tmdb_id=tmdb_id), extras, EXTRAS_CACHE_SECONDS)
        found[tmdb_id] = extras
    return found


def _fetch_extras(connector, tmdb_id):
    """Return one movie's directors and other names, or None if TMDB could not be asked."""
    try:
        payload = connector.get_movie_details(tmdb_id, append=EXTRAS_SECTIONS)
    except (requests.RequestException, ValueError):
        # A result whose details are out of reach still names its movie; no director beats a failed
        # search.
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
    seen = {(payload.get(field) or "").casefold() for field in ("title", "original_title")}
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


def movie_rating_strip(movie):
    """A movie's external badges for a page render, read from cache alone.

    Never a network call: the page must not wait on Rotten Tomatoes or IMDb.
    """
    cached = cache.get(movie_cache_key(movie.pk))
    if cached is not None:
        return {"rating_badges": cached, "ratings_warm": True}
    placeholder = tmdb_badge(
        movie.tmdb_vote_average, movie.tmdb_vote_count, url=tmdb_movie_url(movie.tmdb_id)
    )
    return {"rating_badges": [placeholder] if placeholder else [], "ratings_warm": False}


def movie_more_at(movie):
    return movie_links(tmdb_id=movie.tmdb_id, imdb_id=movie.imdb_id)


def movie_where_to_watch(movie, viewer=None):
    """Where the reader can watch a film: their own media server first, then TMDB's list.

    The server comes from *their* connection, offered to nobody else.
    """
    ids = {"tmdb": movie.tmdb_id, "imdb": movie.imdb_id}
    return where_to_watch(
        movie.watch_providers,
        tmdb_page=tmdb_movie_url(movie.tmdb_id),
        viewer=viewer,
        own=browse.open_at(viewer, browse.MOVIE, title=movie.title, ids=ids),
    )


def movie_ratings_fetch(movie, *, client_ip, reach_out):
    """The fragment's badges: cache-first, and a cold fetch only if not throttled.

    A cold one reaches out only if ``reach_out`` and under budget: no id-enumeration fan-out.
    """
    cached = cache.get(movie_cache_key(movie.pk))
    if cached is not None:
        return cached
    if not reach_out or not may_fetch(client_ip):
        return []
    return warm_movie_ratings(movie)


def warm_movie_ratings(movie):
    key = movie_cache_key(movie.pk)
    cached = cache.get(key)
    if cached is not None:
        return cached
    badges = movie_badges(
        tmdb_id=movie.tmdb_id,
        title=movie.title,
        # A row from the database gives a date; guard the year read against an in-memory string.
        year=getattr(movie.release_date, "year", None),
        imdb_id=movie.imdb_id,
        vote_average=movie.tmdb_vote_average,
        vote_count=movie.tmdb_vote_count,
    )
    # TMDB rides along from the row: a TMDB-only strip means the outside sources gave nothing, so
    # keep it a day.
    external = any(b["source"] != "tmdb" for b in badges)
    cache.set(key, badges, CACHE_TTL if external else MISS_TTL)
    return badges


@transaction.atomic
def sensitive_titles_save(treatments: dict[str, str]) -> dict:
    """Save how this server treats each kind of sensitive title; what changed, by kind."""
    row = CatalogueSettings.objects.select_for_update().filter(pk=1).first()
    row = row or CatalogueSettings(pk=1)
    before = {kind: row.sensitive_titles.get(kind, DEFAULTS[kind]) for kind in DEFAULTS}
    changes = {
        kind: [before[kind], treatments[kind]]
        for kind in DEFAULTS
        if before[kind] != treatments[kind]
    }
    if changes:
        row.sensitive_titles = {kind: treatments[kind] for kind in DEFAULTS}
        row.full_clean()
        row.save()
    return changes
