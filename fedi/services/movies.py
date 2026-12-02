"""Tie a movie a peer talks about to the movie this server holds, by the ``movie`` extension's
ids (AS2 Core §3.3).
"""

from __future__ import annotations

from urllib.parse import urlparse

import requests
from django.conf import settings
from django.urls import reverse
from django.utils.dateparse import parse_date, parse_datetime

from connectors.tmdb_connector import (
    TMDbConnector,
    TmdbUnavailable,
    knows_no_such_title,
    why_tmdb_failed,
)
from fedi.audience import audience_of
from fedi.models import FediRemoteActor, FediRemoteReview, note_spellings
from fedi.services.credits import credit_names
from fedi.services.languages import language_of
from fedi.services.pieces import (
    MOVIE_CATEGORY,
    MOVIE_TYPE,
    RATING_BEST,
    RATING_UNSCALED_WORST,
    WIRE_COMPLETE,
    WIRE_WISHLIST,
    as_int,
    catalogue_href,
    content_warning,
    external_urls,
    labelled,
    mark_in,
    tags_in,
)
from fedi.utils import (
    PeerUnavailable,
    absolute_url,
    actor_spellings,
    ensure_movie,
    fetch_ap_object,
    peer_moment,
    same_actor,
)
from fedi.utils_remote import local_movie, local_movie_id, peer_link
from moviebuff.catalogues import (
    CATALOGUES,
    MOVIE,
    SOURCE_PEER,
    catalogue_urls,
    ids_in,
    source_rank,
)
from moviebuff.logs import log_evt
from moviebuff.sensitive import categories_in
from moviebuff.viewing_dates import Precision
from moviebuff.viewings import kept_review
from movies.models import CANONICAL_PROVIDERS, Movie, MovieAlias
from movies.selectors import resolve_movie
from movies.services import remember_external_id

AS2 = "https://www.w3.org/ns/activitystreams"

# ActivityStreams 2.0 Core §3.3: what a note records, said outright rather than parsed from
# prose.
ACTION_FIELD = "movieAction"
WATCHED = "watched"
# A run under way: a series only, never a film. A series is watched once every announced
# episode is seen.
WATCHING = "watching"
WATCHLIST = "watchlist"
KNOWN_ACTIONS = frozenset({WATCHED, WATCHING, WATCHLIST})

# One table for the two vocabularies (our own field, which MovieBuff peers read, and the shelf
# words a catalogue reads), so a note cannot say two things.
ACTION_TO_WIRE = {WATCHED: WIRE_COMPLETE, WATCHLIST: WIRE_WISHLIST}

# Catalogue addresses live in one table for both directions (:mod:`moviebuff.catalogues`), so a
# film is recognised by any of its ids, not only TMDB's.

# What leaves the question of which title a note names open, rather than answered.
TITLE_UNANSWERED = (TmdbUnavailable, PeerUnavailable)

# What TMDB calls a field, and what this project calls it.
TMDB_FIELDS = {
    "title": "title",
    "overview": "overview",
    "release_date": "release_date",
    "original_language": "original_language",
    "budget": "budget",
    "runtime": "runtime",
    "vote_average": "tmdb_vote_average",
    "vote_count": "tmdb_vote_count",
    "imdb_id": "imdb_id",
    "poster_path": "tmdb_poster_path",
}


def ensure_movie_from_note(obj: dict, *, allow_fetch: bool = False) -> Movie | None:
    """Return the local movie a note is about, creating it when it is unknown.

    ``allow_fetch`` is off so a page render never makes a request.
    """
    reference = _movie_reference(obj)
    movie = _movie_from_identifiers(obj, allow_fetch=allow_fetch)
    if movie is None:
        return movie_from_reference(reference, allow_fetch=allow_fetch, named_from=obj.get("id"))
    if allow_fetch and _host(reference) and _host(reference) == _host(obj.get("id")):
        remember_alias(movie, reference)
    return movie


def _movie_from_identifiers(obj: dict, *, allow_fetch: bool) -> Movie | None:
    """Return the movie named by the ``movie`` extension a note carries.

    Every id is tried before cataloguing, so a held film is never copied.
    """
    movie_obj = obj.get("movie")
    if not isinstance(movie_obj, dict):
        return None
    ids = _ids_in(movie_obj)
    if not ids:
        return None
    movie = _film_named_by(ids, allow_fetch=allow_fetch)
    if movie is None:
        return None
    if not allow_fetch:
        return movie
    _remember_the_rest(movie, ids)
    return enrich_from_tmdb(movie)


def _film_named_by(ids: dict, *, allow_fetch: bool) -> Movie | None:
    """Return the film ``ids`` name, as this server established it or TMDB answers.

    An id only another server filed names nothing here: anybody could file any number.
    """
    movie = _resolve_any(ids, believe_peers=False)
    if movie is None and allow_fetch:
        movie = _vouched_for_by_tmdb(ids)
    return movie


def enrich_from_tmdb(movie: Movie) -> Movie:
    """Fill in from TMDB what the payload a film arrived in did not say.

    Only empty fields are filled; a film without a TMDB id is returned as it stands.
    """
    if not movie.tmdb_id:
        return movie
    if movie.title and movie.overview and movie.release_date and movie.tmdb_poster_path:
        return movie
    try:
        connector = TMDbConnector(api_key=settings.TMDB_API_KEY)
        data = connector.get_movie_details(movie.tmdb_id)
    except Exception:
        return movie
    return _filled_from(movie, data)


def _filled_from(movie: Movie, data: dict) -> Movie:
    """Fill the fields of ``movie`` still empty from what TMDB said of it."""
    fields = []
    for src, dest in TMDB_FIELDS.items():
        value = data.get(src)
        if value and not getattr(movie, dest):
            setattr(movie, dest, value)
            fields.append(dest)
    kinds = categories_in(data)
    if kinds is not None and movie.sensitive_categories is None:
        movie.sensitive_categories = kinds
        fields.append("sensitive_categories")
    if fields:
        movie.save(update_fields=fields)
        # TMDB values arrive as strings and floats; reload so callers get them with the types
        # the model declares.
        movie.refresh_from_db()
    return movie


def _movie_reference(obj: dict) -> str:
    """Return the address of the movie object a note points at, if it names one.

    A ``tag`` naming another kind of work is left alone, or a show becomes a film.
    """
    for tag in tags_in(obj):
        if tag.get("type") != MOVIE_TYPE:
            continue
        href = tag.get("href")
        if isinstance(href, str) and href:
            return href
    return "" if catalogue_href(obj) else mark_in(obj).work


def remember_alias(movie: Movie, url: str) -> None:
    """Record that ``url`` names ``movie``, so it resolves without asking again."""
    if not url or local_movie_id(url) is not None:
        return
    MovieAlias.objects.get_or_create(url=url, defaults={"movie": movie})


def movie_from_reference(
    reference: str, *, allow_fetch: bool, named_from: str = ""
) -> Movie | None:
    """Return the movie a peer's address names, fetching it only when allowed.

    Raises :class:`PeerUnavailable` when its server could not say.
    """
    if not reference:
        return None
    local_id = local_movie_id(reference)
    if local_id is not None:
        # ``local_movie``, not a plain lookup: an address of ours naming a deleted row still
        # names the film it was merged into.
        movie = local_movie(local_id)
        if movie is not None:
            return movie
    alias = MovieAlias.objects.filter(url=reference).select_related("movie").first()
    if alias is not None:
        return alias.movie
    if not allow_fetch:
        return None
    data = fetch_ap_object(reference, raise_unavailable=True, named_from=named_from)
    if not isinstance(data, dict):
        return None
    # A document is only allowed to speak for the address it was fetched from.
    if data.get("id") != reference:
        return None
    # Nothing says what an address read off a piece holds: a catalogue also has books, records,
    # games, so what stands there must say it is a film.
    if data.get("type") != MOVIE_TYPE:
        return None
    return movie_from_catalogue_object(data, fetched_from=reference)


def _ids_in(data: dict) -> dict:
    """Return every catalogue id an object carries, as provider to value.

    Outright fields (MovieBuff) win over ``external_resources`` addresses (NeoDB).
    """
    ids = {}
    tmdb_id = as_int(data.get("tmdb_id"))
    if tmdb_id is not None:
        ids["tmdb"] = str(tmdb_id)
    # ``imdb`` on a catalogue object, ``imdb_id`` in the extension a note carries.
    imdb_id = data.get("imdb") or data.get("imdb_id")
    if isinstance(imdb_id, str) and imdb_id:
        ids["imdb"] = imdb_id
    for provider, value in ids_in(MOVIE, external_urls(data)).items():
        ids.setdefault(provider, value)
    return ids


def _resolve_any(ids: dict, *, believe_peers: bool) -> Movie | None:
    """Return the first film any of ``ids`` names, surest id first.

    A bag naming two different films is never merged on a peer's say-so.
    """
    for provider in CATALOGUES[MOVIE]:
        value = ids.get(provider)
        if value is None:
            continue
        movie = resolve_movie(provider, value, believe_peers=believe_peers)
        if movie is not None:
            return movie
    return None


def _remember_the_rest(movie: Movie, ids: dict) -> None:
    """File the secondary ids an object carried, so they resolve without asking.

    Filed as a peer's word, the weakest standing: TMDB or a table displaces it.
    """
    for provider, value in ids.items():
        if provider not in CANONICAL_PROVIDERS:
            remember_external_id(movie, provider, value, source=SOURCE_PEER)


def movie_from_catalogue_object(data: dict, *, fetched_from: str = "") -> Movie | None:
    """Return the local movie a peer's catalogue object describes.

    Only addresses on the fetched server are remembered. Raises :class:`TmdbUnavailable`.
    """
    for url in external_urls(data):
        movie = local_movie(local_movie_id(url))
        if movie is not None:
            remember_alias(movie, fetched_from)
            return movie

    ids = _ids_in(data)
    if not ids:
        return None
    movie = _film_named_by(ids, allow_fetch=True)
    if movie is None:
        return None
    _remember_the_rest(movie, ids)
    remember_alias(movie, fetched_from)
    home = _host(fetched_from)
    for url in external_urls(data):
        # A catalogue address is an id, already filed as one; only an address that names no
        # catalogue is a peer's own page worth remembering.
        if home and _host(url) == home and not ids_in(MOVIE, [url]):
            remember_alias(movie, url)
    return enrich_from_tmdb(movie)


def film_on_a_peers_word(data: dict) -> Movie | None:
    """Return the film only another server's filed id says a document describes.

    For a person searching: nothing is paired, filed or published.
    """
    movie = _resolve_any(_ids_in(data), believe_peers=True)
    return enrich_from_tmdb(movie) if movie is not None else None


def _host(url) -> str:
    try:
        return (urlparse(url).hostname or "") if isinstance(url, str) and url else ""
    except ValueError:
        return ""


def _vouched_for_by_tmdb(ids: dict) -> Movie | None:
    """Catalogue the film a peer's TMDB or IMDb number names, once TMDB knows it.

    ``None`` when TMDB holds no such film; :class:`TmdbUnavailable` when it could not say.
    """
    tmdb_id = as_int(ids.get("tmdb"))
    if tmdb_id is None and not ids.get("imdb"):
        return None
    connector = TMDbConnector(api_key=settings.TMDB_API_KEY)
    try:
        if tmdb_id is None:
            tmdb_id = as_int(connector.find_movie_by_imdb(ids["imdb"]))
            if tmdb_id is None:
                return None
        data = connector.get_movie_details(tmdb_id)
    except (requests.RequestException, ValueError) as exc:
        if knows_no_such_title(exc):
            return None
        # A ``requests`` error quotes the address, and TMDB's key travels in the address:
        # neither its text nor its chain may reach a worker's log.
        reason = why_tmdb_failed(exc)
        log_evt("remote.movie.unchecked", tmdb_id=tmdb_id, error=reason)
        raise TmdbUnavailable(reason) from None
    if not isinstance(data, dict) or as_int(data.get("id")) != tmdb_id:
        return None
    movie = ensure_movie(
        tmdb_id=tmdb_id,
        imdb_id=data.get("imdb_id") or "",
        title="",
        overview="",
        tmdb_poster_path="",
    )
    return _filled_from(movie, data)


def release_date_of(movie: Movie):
    """Return the release date as a date, however the caller assigned it.

    Django keeps the assigned value until reload, so an in-memory movie may hold a string.
    """
    value = movie.release_date
    return parse_date(value) if isinstance(value, str) else value


def movie_tag(movie: Movie) -> dict:
    """Return the ``tag`` entry that points a note at the movie it is about.

    A server that knows nothing about movies renders the note and drops this.
    """
    release_date = release_date_of(movie)
    year = release_date.year if release_date else None
    return {
        "type": MOVIE_TYPE,
        "href": absolute_url(reverse("movie_details", args=[movie.id])),
        "name": f"{movie.title} ({year})" if year else movie.title,
    }


def movie_ids(movie: Movie) -> dict:
    """Every catalogue id this server publishes for a film, anchors first.

    An anchor on the row is never overridden by a stray secondary row claiming to be one.
    """
    ids = {}
    if movie.tmdb_id is not None:
        ids["tmdb"] = movie.tmdb_id
    if movie.imdb_id:
        ids["imdb"] = movie.imdb_id
    for external in sorted(movie.external_ids.all(), key=lambda row: source_rank(row.source)):
        # Only a catalogue with an address, and never a peer's word: believing it is not
        # repeating it.
        if external.provider in CATALOGUES[MOVIE] and external.source != SOURCE_PEER:
            ids.setdefault(external.provider, external.value)
    return ids


def movie_ap_object(movie: Movie) -> dict:
    """Return the ActivityStreams representation of a movie this server holds.

    Every held id goes in ``external_resources`` so a peer knowing another recognises it.
    """
    movie_url = absolute_url(reverse("movie_details", args=[movie.id]))
    external = [{"url": url} for url in catalogue_urls(MOVIE, movie_ids(movie))]
    external.extend({"url": alias.url} for alias in movie.aliases.all())

    obj = {
        "@context": [
            AS2,
            {
                "moviebuff": "https://moviebuff.social/ns#",
                "imdb": "moviebuff:imdb",
                "tmdb_id": "moviebuff:tmdb_id",
                "release_date": "moviebuff:release_date",
                "external_resources": "moviebuff:external_resources",
                "cover_image_url": "moviebuff:cover_image_url",
                "localized_title": "moviebuff:localized_title",
                "localized_description": "moviebuff:localized_description",
                "director": "moviebuff:director",
                "playwright": "moviebuff:playwright",
                "actor": "moviebuff:actor",
                "category": "moviebuff:category",
            },
        ],
        "id": movie_url,
        "type": MOVIE_TYPE,
        "category": MOVIE_CATEGORY,
        "url": movie_url,
        "name": movie.title,
        "external_resources": external,
    }
    # The title again, labelled with its language: a catalogue keeps no bare title, so a film
    # it cannot match is stored with none.
    obj["localized_title"] = labelled(movie.title)
    release_date = release_date_of(movie)
    if movie.overview:
        obj["summary"] = movie.overview
        obj["localized_description"] = labelled(movie.overview)
    if release_date:
        obj["release_date"] = release_date.isoformat()
    if movie.imdb_id:
        obj["imdb"] = movie.imdb_id
    if movie.tmdb_id is not None:
        obj["tmdb_id"] = movie.tmdb_id
    if movie.poster_url_large:
        # Poster twice: an ActivityStreams reader wants an ``Image``, a catalogue reads
        # ``cover_image_url``.
        obj["image"] = {"type": "Image", "url": movie.poster_url_large}
        obj["cover_image_url"] = movie.poster_url_large
    obj.update(credit_names(movie))
    return obj


def rating_of(obj: dict) -> float | None:
    """Return the rating a note carries, out of five, or nothing.

    A catalogue peer's ``Rating`` piece is rescaled from its declared bounds.
    """
    rating = obj.get("rating")
    if rating is not None and not isinstance(rating, bool):
        try:
            rating = float(rating)
        except (TypeError, ValueError):
            rating = None
        # A grade outside the scale is not one; the note may still have said it properly in a
        # piece.
        if rating is not None and RATING_UNSCALED_WORST <= rating <= RATING_BEST:
            return rating
    return mark_in(obj).rating


def review_of(obj: dict) -> str:
    """Return the text a note carries, as the plain text this server keeps.

    Escaped where rendered: sanitizing here would store entities a second escaping shows raw.
    """
    review = obj.get("review")
    if not isinstance(review, str) or not review.strip():
        review = mark_in(obj).review
    return kept_review(review.strip())


def watched_date_of(obj: dict):
    """Return the day a note says the movie was watched on.

    ``startTime`` is a dateTime (AS2 §4.5) but a viewing is a day: both are accepted.
    """
    raw = obj.get("startTime")
    if not isinstance(raw, str) or not raw:
        return None
    try:
        moment = parse_datetime(raw)
        return moment.date() if moment is not None else parse_date(raw)
    except ValueError:
        return None


# A dateTime cannot say it stands for a month or a year; a day is said by leaving the field out.
START_TIME_PRECISION = "startTimePrecision"
_ROUGH = (Precision.MONTH, Precision.YEAR)


def start_time_precision(precision: str | None) -> dict:
    """Return the field saying ``startTime`` is only a month or a year, or nothing."""
    return {START_TIME_PRECISION: precision} if precision in _ROUGH else {}


def precision_said(obj: dict) -> str:
    """Return the precision a note declares for its ``startTime``, ``""`` when none."""
    said = obj.get(START_TIME_PRECISION)
    return said if said in _ROUGH else ""


def upsert_remote_review(
    remote_actor: FediRemoteActor, obj: dict, *, allow_fetch: bool = True
) -> FediRemoteReview | None:
    """File a peer's viewing under the local movie, or drop it if it is not one.

    Raises :data:`TITLE_UNANSWERED`, touching nothing.
    """
    ap_id = obj.get("id")
    if not isinstance(ap_id, str) or not ap_id:
        return None
    held = FediRemoteReview.objects.filter(ap_id=ap_id).values_list("remote_actor_id", flat=True)
    if held and not same_actor(held[0], remote_actor.id):
        # Somebody else's entry: a post naming its address is not an edit of it.
        log_evt("remote.review.not_theirs", remote_actor=remote_actor.id, ap_id=ap_id)
        return None

    # Ingestion is where a movie may be fetched: it runs off the request cycle.
    movie = ensure_movie_from_note(obj, allow_fetch=allow_fetch)
    if movie is None and not allow_fetch:
        # Nobody was asked, which says nothing about what the note names.
        return None
    rating = rating_of(obj)
    review = review_of(obj)

    if movie is None or (rating is None and not review):
        FediRemoteReview.objects.filter(
            ap_id=ap_id, remote_actor_id__in=actor_spellings(remote_actor.id)
        ).delete()
        return None

    url = obj.get("url")
    remote_review, _ = FediRemoteReview.objects.update_or_create(
        ap_id=ap_id,
        defaults={
            "remote_actor": remote_actor,
            "movie": movie,
            "rating": rating,
            "review": review,
            "language": language_of(obj) if review else "",
            "warning": content_warning(obj),
            "watched_date": watched_date_of(obj),
            "published": peer_moment(obj.get("published")),
            "url": peer_link(url),
            "audience": audience_of({"object": obj}),
        },
    )
    return remote_review


def forget_remote_review(remote_actor_id: str, object_id: str) -> int:
    """Drop the viewing a peer deleted (ActivityPub §6.4).

    Scoped to the sender: a signature says who sent the ``Delete``, not that the post is theirs.
    """
    if not object_id:
        return 0
    removed, _ = FediRemoteReview.objects.filter(
        remote_actor_id__in=actor_spellings(remote_actor_id), ap_id__in=note_spellings(object_id)
    ).delete()
    return removed
