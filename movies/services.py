"""Keeping a movie's catalogue record, and what it needs beyond its own row.

Five jobs, all of them about a film and the outside world: refreshing the
record from TMDB, filing the ids other catalogues give it, folding two rows
together once those ids show they name one film, giving a page of search
results the names TMDB does not put in them, and reading the external rating
strip out of cache.
"""

import time
from concurrent.futures import ThreadPoolExecutor

import requests
from django.conf import settings
from django.core.cache import cache
from django.db import IntegrityError, transaction
from django.dispatch import Signal

from connections import browse
from connectors.tmdb_connector import TMDbConnector
from fedi.models import FediRemoteActivity, FediRemoteListItem, FediRemoteReview
from fedi.utils_remote import local_movie_url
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
from moviebuff.shelf_rows import retract
from moviebuff.visibility import default_for
from moviebuff.where_to_watch import where_to_watch

from .models import (
    CANONICAL_PROVIDERS,
    Movie,
    MovieAlias,
    MovieExternalId,
    Watched,
    Watchlist,
)
from .releases import home_releases, store_providers, store_releases

# A film read from TMDB within this window is served from the database, the way
# a show is. Past it the next reader pays for one refresh.
CATALOGUE_TTL = 24 * 60 * 60

# Both ride along with the film on the one call: the per-country release list,
# the only place TMDB says when a film reached streaming or disc, and where a
# subscription carries it. Neither costs a request of its own.
# The translations too, so a page can show a title and its summary in the
# language of whoever reads it (moviebuff.catalogue_language), and the credits,
# which the people app keeps (see :data:`movie_read`).
DETAIL_SECTIONS = "release_dates,watch/providers,translations,credits"

# Sent once a film has been read from TMDB, with ``movie`` and the ``payload``
# as TMDB answered it: what another app keeps of that answer, it keeps from here.
# For the apps this one cannot import without importing itself back.
movie_read = Signal()


def remember_external_id(movie, provider, value, *, source=SOURCE_PEER):
    """Record that ``provider``/``value`` names ``movie``, idempotently.

    The movie half of :func:`tv.services.external_ids.remember_external_id`, and what
    :func:`fedi.services.movies.remember_alias` does for a peer's address: an id
    seen once is filed against the film it named, so it resolves next time
    without asking.

    An id names one thing, so the pairing is exclusive and a disagreement has to
    be settled rather than averaged. ``source`` says where this one came from,
    and the better-placed source wins — see :func:`moviebuff.catalogues.outranks`.
    Equal standing leaves what is recorded alone, so a second writer no better
    placed than the first does not get to overturn it.

    A repointed id merges nothing. A source that was wrong about which film an id
    names has shown itself wrong, not shown the two films to be one.

    The canonical anchors are refused here: they belong on the film's own
    columns, and the resolver reads them only there.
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
        # Another writer filed the same id between the read and the insert. The
        # savepoint is what leaves the surrounding transaction usable.
        external = MovieExternalId.objects.filter(provider=provider, value=value).first()
        if external is None:
            raise
        return _settle_external_id(external, movie, source)


def _contradicts_a_better_source(movie, provider, value, source):
    """Say whether this film is already given a different id there, on better word.

    Checking the claim itself rather than only the row it would land on. A peer
    offering ``mal:99`` for a film a correspondence table has already numbered
    ``mal:43`` is contradicting what this server knows, even though nothing yet
    holds ``mal:99`` and the write would collide with nothing.

    It costs the rare film that genuinely carries two numbers at one catalogue —
    the mapping shows three in eight thousand — the second of them, when it is a
    lesser source offering it. Refusing a contradiction is worth more than
    recording an id that is right three times in a thousand.
    """
    held = (
        MovieExternalId.objects.filter(movie=movie, provider=provider).exclude(value=value).first()
    )
    return held is not None and outranks(held.source, source)


def _settle_external_id(external, movie, source):
    """Apply the precedence rule to an id already paired with a film."""
    if external.movie_id == movie.pk:
        # The same pairing said again. Hold it on the better source, so the next
        # writer to disagree has more to beat.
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


# Everything that names a film. Moving them is a plain update in each case: the
# columns that could collide — an alias address, an external id, a note's own id
# — are unique across their whole table rather than per film, so no two rows can
# ever be carrying the same value into the survivor.
ENTRIES_NAMING_A_MOVIE = (
    Watched,
    Watchlist,
    MovieAlias,
    MovieExternalId,
    FediRemoteActivity,
    FediRemoteReview,
    FediRemoteListItem,
)


# Sent inside the merge, before ``drop`` is deleted, with ``keep`` and ``drop``:
# what another app files against a film moves across here or goes with it. For
# the apps this one cannot import without importing itself back.
movie_merging = Signal()


def merge_movies(*, keep, drop):
    """Fold ``drop`` into ``keep``, delete it, and return ``keep``.

    Two rows turn out to name one film. It happens when an id settles a question
    the catalogue could not: a peer delivers a note about a film held here under
    an identifier nothing had yet paired with it, or a film known only to an
    anime list turns out to have been listed on TMDB all along. That is not a
    conflict to arbitrate but a fact to record — everything filed against
    ``drop`` moves across, and ``drop`` goes.

    ``keep`` should be the older row: the one peers are likelier to already
    address, and the one named in notes that have already been delivered. The
    address ``drop`` answered on is not lost either — it stays behind as an
    alias, so a peer still holding it lands on the surviving film.

    The runtime counterpart of ``movies.0020``, which does this once across a
    whole table. Deliberately not shared code: a migration has to reproduce the
    transformation as it stood at its point in history, and this one moves a
    table that 0020 runs before the creation of.
    """
    if keep.pk == drop.pk:
        return keep
    with transaction.atomic():
        for model in ENTRIES_NAMING_A_MOVIE:
            model.objects.filter(movie=drop).update(movie=keep)
        _collapse_shelf_duplicates(keep)
        _keep_the_old_address(keep, drop)
        movie_merging.send(sender=type(keep), keep=keep, drop=drop)
        drop.delete()
        _adopt_identity(keep, drop)
    return keep


def _collapse_shelf_duplicates(keep):
    """Leave one watchlist row per member.

    The table does not constrain its pairing, so a film both rows were on would
    otherwise sit twice on the same shelf. A viewing is left alone: two rows
    there are two viewings, which is what a rewatch is.
    """
    _keep_the_first_per(Watchlist.objects.filter(movie=keep), "user_id")


def _keep_the_first_per(rows, field):
    seen = set()
    for row in rows.order_by("pk"):
        owner = getattr(row, field)
        if owner in seen:
            row.delete()
        else:
            seen.add(owner)


def _keep_the_old_address(keep, drop):
    """File the merged film's own page as another address for the survivor.

    A peer that met the film before the merge holds this server's URL for the row
    about to disappear. Written straight rather than through
    :func:`fedi.services.movies.remember_alias`, which refuses local addresses:
    that guard exists to stop a peer's copy of our own URL being filed as theirs,
    and this is the one case where the address really is ours to give away.
    """
    MovieAlias.objects.get_or_create(url=local_movie_url(drop.pk), defaults={"movie": keep})


def _adopt_identity(keep, drop):
    """Take on the ids the merged row carried and the survivor lacked.

    The point of the whole operation in the case that motivates it: a film
    catalogued from an anime list alone, holding no TMDB number, keeps the number
    of the row it absorbed. Run after the delete because both columns are unique
    and two rows cannot hold one value at once — a deleted instance keeps its
    field values in memory, only its primary key is cleared.

    Nothing else is copied over. A row that has just gained a TMDB id reads as
    stale to :func:`_needs_refresh`, so the next visit fills the rest from TMDB.
    """
    adopted = [
        field
        for field in ("tmdb_id", "imdb_id")
        if not getattr(keep, field) and getattr(drop, field)
    ]
    if not adopted:
        return
    for field in adopted:
        setattr(keep, field, getattr(drop, field))
    keep.save(update_fields=adopted)


def catalogue_movie(tmdb_id, *, data=None, connector=None):
    """Return the film TMDB numbers ``tmdb_id``, cataloguing it the first time.

    The show side's :func:`tv.services.catalogue.ensure_show` for a film, and the one place
    a TMDB number becomes a row here: a reader following a TMDB link and an
    import working through somebody's history both arrive at a film this server
    has never held, and both need it catalogued the same way.

    ``data`` is a payload already in hand — a search result the caller has just
    read — which spares the call. Whatever it holds is enough to name the film;
    everything else fills in on the first refresh, which is what opening its page
    does.

    Returns ``None`` when the film is unknown here and TMDB cannot be reached.
    """
    movie = Movie.objects.filter(tmdb_id=tmdb_id).first()
    if movie is not None:
        return movie
    if data is None:
        connector = connector or TMDbConnector(api_key=settings.TMDB_API_KEY)
        try:
            data = connector.get_movie_details(tmdb_id)
        except (requests.RequestException, ValueError):
            return None
    # A film TMDB has only announced carries none of this yet: no summary, no
    # poster, no date. Those columns hold text, never a null, so what is missing
    # is stored as nothing at all and filled in on a later refresh. Keyed on the
    # id TMDB answers with rather than the one asked for, since it retires ids by
    # pointing them at the film that kept them; and read back rather than
    # inserted blindly, so two callers arriving on a film nobody has opened yet
    # land on one row instead of racing to make two.
    return Movie.objects.get_or_create(
        tmdb_id=data.get("id") or tmdb_id,
        defaults={
            "title": data.get("title") or "",
            "overview": data.get("overview") or "",
            "release_date": data.get("release_date") or None,
            "tmdb_poster_path": data.get("poster_path") or "",
            # The film's details carry it and a search result does not; kept when
            # there, it is what the next import finds the film by without asking.
            "imdb_id": data.get("imdb_id") or "",
        },
    )[0]


def refresh_movie(movie, *, connector=None, force=False):
    """Bring a film's record up to date when it is missing something or stale.

    Returns the movie either way. TMDB is a third party on the far side of the
    internet: a refresh that times out leaves the page rendering what is already
    known rather than failing on it, the way a show's ingest already does.

    ``force`` is for the calendar warmer, which asks about films whose dates
    have moved rather than films whose page is being drawn. Its whole subject is
    a date that changed under a row this server considers perfectly fresh.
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
    # TMDB sends dates as strings and numbers as floats. Reload so the template
    # renders them with the types the model declares, instead of the raw API
    # values that only match after a second request.
    movie.refresh_from_db()
    return movie


def _needs_refresh(movie):
    """Whether the film was never read whole from TMDB, or was read too long ago.

    A field still empty after a read is one TMDB has nothing for, most films
    having no budget there: asking again at every visit would not fill it, and
    cost a call to TMDB each time the page is drawn. Rows filed from a search
    hit or a peer's entry carry no read date, so they are read on first view.
    """
    return (
        # A film held since before translations were kept fills them in the
        # next time its page is opened, with nothing to run by hand.
        movie.translations is None
        or movie.last_updated is None
        or int(time.time()) - movie.last_updated > CATALOGUE_TTL
    )


def _kept(value, current):
    """Return what TMDB sent, or what is stored when it sent nothing.

    The columns these feed no longer accept NULL, and TMDB sends one for any
    field it has no value for — an absent key and an explicit null both mean
    "leave it alone".
    """
    if value is not None:
        return value
    return current if current is not None else ""


def _apply_details(movie, data):
    """Copy one TMDB payload onto the row, keeping what it does not mention."""
    movie.title = data.get("title") or movie.title
    movie.original_title = data.get("original_title") or movie.original_title
    movie.overview = data.get("overview") or movie.overview
    # TMDB sends an empty string when it has no release date; keep whatever we
    # already know rather than storing a blank.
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
    # TMDB sends a null poster for a film it has no artwork for. The column
    # holds text, so an announced film keeps an empty path rather than failing
    # the save the page depends on.
    movie.tmdb_poster_path = data.get("poster_path") or movie.tmdb_poster_path
    digital, physical = home_releases(data.get("release_dates"))
    movie.digital_release_date = digital or movie.digital_release_date
    movie.physical_release_date = physical or movie.physical_release_date
    # Asked for on every refresh (DETAIL_SECTIONS), so an answer without them
    # has none to give: that is {} and not null, or the film would be asked
    # again at every visit.
    translations = translations_from(data)
    if translations is not None:
        movie.translations = translations
    elif movie.translations is None:
        movie.translations = {}
    movie.last_updated = int(time.time())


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
        cache.set(EXTRAS_CACHE_KEY.format(tmdb_id=tmdb_id), extras, EXTRAS_CACHE_SECONDS)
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
    Cold, it shows the TMDB score already on the row and lets the page fetch the
    rest through the fragment; warm, it is the whole cached strip.
    """
    cached = cache.get(movie_cache_key(movie.pk))
    if cached is not None:
        return {"rating_badges": cached, "ratings_warm": True}
    placeholder = tmdb_badge(
        movie.tmdb_vote_average, movie.tmdb_vote_count, url=tmdb_movie_url(movie.tmdb_id)
    )
    return {"rating_badges": [placeholder] if placeholder else [], "ratings_warm": False}


def movie_more_at(movie):
    """The 'More at' links for a film's page — where to read about it elsewhere."""
    return movie_links(tmdb_id=movie.tmdb_id, imdb_id=movie.imdb_id)


def movie_where_to_watch(movie, viewer=None):
    """Where the reader can watch a film: their own media server first, then TMDB's list.

    The server is drawn from *their* connection and offered to nobody else. See
    :func:`connections.browse.open_at`.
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

    A warm title costs nothing and is never throttled; a cold one reaches out
    only when the caller may (``reach_out``) and is under its per-minute fetch
    budget, so id enumeration cannot fan a burst of outbound requests out
    through this endpoint.
    """
    cached = cache.get(movie_cache_key(movie.pk))
    if cached is not None:
        return cached
    if not reach_out or not may_fetch(client_ip):
        return []
    return warm_movie_ratings(movie)


def warm_movie_ratings(movie):
    """Fetch a movie's full strip once and cache it — the HTMX fragment's work.

    Cache-first, so hitting the fragment repeatedly costs one outbound fetch per
    title per fortnight rather than one per request.
    """
    key = movie_cache_key(movie.pk)
    cached = cache.get(key)
    if cached is not None:
        return cached
    badges = movie_badges(
        tmdb_id=movie.tmdb_id,
        title=movie.title,
        # A row loaded from the database gives a date; guard the year read so an
        # in-memory string never turns a rating fetch into an AttributeError.
        year=getattr(movie.release_date, "year", None),
        imdb_id=movie.imdb_id,
        vote_average=movie.tmdb_vote_average,
        vote_count=movie.tmdb_vote_count,
    )
    # TMDB rides along from the row, so an external score is what makes a hit; a
    # strip that is TMDB only means the outside sources gave nothing — keep it a
    # day and try again, not a fortnight.
    external = any(b["source"] != "tmdb" for b in badges)
    cache.set(key, badges, CACHE_TTL if external else MISS_TTL)
    return badges


# --- The watchlist: one intention, and the rule for taking it back ----------


def shelve_movie(user, movie):
    """Put a film on ``user``'s watchlist, idempotently.

    A row the member took back is not in the way: putting it back is a second
    gesture and gets a second row, so the first stays where it is, marked and
    dated, as the history and as whatever its note is still doing on other
    servers.
    """
    entry = Watchlist.objects.live().filter(user=user, movie=movie).first()
    if entry is None:
        entry = Watchlist.objects.create(user=user, movie=movie, visibility=default_for(user))
    return entry


def unshelve_movie(user, movie, *, forget=False):
    """Take a film off ``user``'s watchlist, by the shelf rule every shelf obeys.

    A slip caught inside the correction window takes its note down with it; past
    that the row is marked and the note stays published, and the peers are told
    the film has left the shelf. See :mod:`moviebuff.shelf_rows`.
    """
    for entry in Watchlist.objects.live().filter(user=user, movie=movie):
        retract(entry, forget=forget)


def unlog_movie(user, movie, *, forget=False):
    """Take a film back out of watched, by the rule every shelf here obeys.

    A viewing of the last hour is a slip and takes its note down with it; an older
    one stops counting anywhere, keeps its note published, and tells the peers the
    film has left the watched shelf. See :mod:`moviebuff.shelf_rows`.
    """
    for entry in Watched.objects.filter(user=user, movie=movie):
        retract(entry, forget=forget)
