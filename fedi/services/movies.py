"""Tie a movie a peer talks about to the movie this server holds.

Two instances name the same movie differently — each numbers its own catalogue —
so the only thing they can agree on is an identifier neither of them owns. The
`movie` extension carries those (ActivityStreams 2.0 Core §3.3), and everything
here resolves them to a local :class:`~movies.models.Movie` before a viewing
read from a peer is filed against it.
"""

from __future__ import annotations

import re

from django.conf import settings
from django.urls import reverse
from django.utils.dateparse import parse_date, parse_datetime

from connectors.tmdb_connector import TMDbConnector
from fedi.models import FediRemoteActor, FediRemoteReview
from fedi.utils import absolute_url, ensure_movie, fetch_ap_object
from fedi.utils_remote import local_movie, local_movie_id
from movies.models import Movie, MovieAlias

AS2 = "https://www.w3.org/ns/activitystreams"

# The type NeoDB gives a movie in its catalogue. Reusing it, rather than minting
# a private one, is what lets the other federated movie catalogue read this.
MOVIE_TYPE = "Movie"

# ActivityStreams 2.0 Core §3.3: what a note is a record of, said outright.  The
# sentence a note carries says it too, but only in English and only to a reader,
# and a peer should not have to parse prose to know what it is looking at.
ACTION_FIELD = "movieAction"
WATCHED = "watched"
WATCHLIST = "watchlist"
KNOWN_ACTIONS = frozenset({WATCHED, WATCHLIST})

# Where a movie is catalogued outside the Fediverse, in both directions: written
# into what this server publishes, and read back out of what a peer publishes.
TMDB_URL = "https://www.themoviedb.org/movie/{}"
IMDB_URL = "https://www.imdb.com/title/{}/"
_TMDB_URL_RE = re.compile(r"^https?://(?:www\.)?themoviedb\.org/movie/(\d+)")
_IMDB_URL_RE = re.compile(r"^https?://(?:www\.)?imdb\.com/title/(tt\d+)")

# A peer decides how long its own reviews are; this bounds what we keep of one.
MAX_REVIEW_CHARS = 2000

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

    Resolution runs cheapest first: the identifiers the note carries, then the
    movie object it points at — this server's own page, an address already paired
    with a movie, and only then the network. ``allow_fetch`` stays off by default
    so a page render can never turn into an outbound request; ingestion, which
    runs off the request cycle, turns it on.
    """
    reference = _movie_reference(obj)
    movie = _movie_from_identifiers(obj) or _movie_from_reference(
        reference, allow_fetch=allow_fetch
    )
    if movie is not None:
        remember_alias(movie, reference)
    return movie


def _movie_from_identifiers(obj: dict) -> Movie | None:
    """Return the movie named by the ``movie`` extension a note carries.

    ActivityStreams 2.0 Core §3.3 allows objects to be extended with
    non-standard properties such as ``movie``. MovieBuff uses ``tmdb_id`` and
    ``imdb_id`` from this extension to populate its database.
    """
    movie_obj = obj.get("movie")
    if not isinstance(movie_obj, dict):
        return None
    tmdb_id = movie_obj.get("tmdb_id")
    imdb_id = movie_obj.get("imdb_id")
    if tmdb_id is None and not imdb_id:
        return None
    # Leave the release date unset rather than inventing one: a placeholder here
    # is indistinguishable from real data, and the enrichment below only fills
    # fields that are still empty.
    movie = ensure_movie(
        tmdb_id=tmdb_id,
        imdb_id=imdb_id,
        title="",
        overview="",
        tmdb_poster_path="",
    )
    # Without a TMDb identifier we cannot enrich metadata, but we still return
    # the ensured ``Movie`` instance.
    if not movie.tmdb_id:
        return movie
    if movie.title and movie.overview and movie.release_date and movie.tmdb_poster_path:
        return movie
    try:
        connector = TMDbConnector(api_key=settings.TMDB_API_KEY)
        data = connector.get_movie_details(movie.tmdb_id)
    except Exception:
        return movie
    fields = []
    for src, dest in TMDB_FIELDS.items():
        value = data.get(src)
        if value and not getattr(movie, dest):
            setattr(movie, dest, value)
            fields.append(dest)
    if fields:
        movie.save(update_fields=fields)
        # TMDB values arrive as strings and floats; reload so callers get them
        # with the types the model declares.
        movie.refresh_from_db()
    return movie


def _movie_reference(obj: dict) -> str:
    """Return the address of the movie object a note points at, if it names one.

    Carried in ``tag`` the way NeoDB carries its catalogue items, so a server
    that knows nothing of movies still shows the note and ignores the entry.
    """
    for tag in obj.get("tag") or []:
        if not isinstance(tag, dict) or tag.get("type") != MOVIE_TYPE:
            continue
        href = tag.get("href")
        if isinstance(href, str) and href:
            return href
    return ""


def remember_alias(movie: Movie, url: str) -> None:
    """Record that ``url`` names ``movie``, so it resolves without asking again."""
    if not url or local_movie_id(url) is not None:
        return
    MovieAlias.objects.get_or_create(url=url, defaults={"movie": movie})


def _movie_from_reference(reference: str, *, allow_fetch: bool) -> Movie | None:
    """Return the movie a peer's address names, fetching it only when allowed."""
    if not reference:
        return None
    local_id = local_movie_id(reference)
    if local_id is not None:
        # ``local_movie`` and not a plain lookup: an address of ours that no
        # longer names a row still names the film that row was merged into.
        movie = local_movie(local_id)
        if movie is not None:
            return movie
    alias = MovieAlias.objects.filter(url=reference).select_related("movie").first()
    if alias is not None:
        return alias.movie
    if not allow_fetch:
        return None
    data = fetch_ap_object(reference)
    if not isinstance(data, dict):
        return None
    # A document is only allowed to speak for the address it was fetched from.
    if data.get("id") != reference:
        return None
    return _movie_from_catalogue_object(data)


def _identifiers_in(data: dict) -> tuple[int | None, str]:
    """Return the TMDB and IMDb ids a catalogue object carries, however spelled."""
    tmdb_id = data.get("tmdb_id")
    try:
        tmdb_id = int(tmdb_id) if tmdb_id is not None else None
    except (TypeError, ValueError):
        tmdb_id = None
    imdb_id = data.get("imdb")
    imdb_id = imdb_id if isinstance(imdb_id, str) else ""
    for url in _external_urls(data):
        match = _TMDB_URL_RE.match(url)
        if match and tmdb_id is None:
            tmdb_id = int(match.group(1))
        match = _IMDB_URL_RE.match(url)
        if match and not imdb_id:
            imdb_id = match.group(1)
    return tmdb_id, imdb_id


def _external_urls(data: dict) -> list[str]:
    """Return the addresses a catalogue object lists for the same movie."""
    urls = []
    for resource in data.get("external_resources") or []:
        if isinstance(resource, dict) and isinstance(resource.get("url"), str):
            urls.append(resource["url"])
    return urls


def _movie_from_catalogue_object(data: dict) -> Movie | None:
    """Return the local movie a peer's catalogue object describes.

    A peer republishes the addresses it already pairs with the movie, so one of
    them may be this server's own page — which settles the question without
    matching identifiers at all.
    """
    for url in _external_urls(data):
        local_id = local_movie_id(url)
        if local_id is not None:
            movie = Movie.objects.filter(id=local_id).first()
            if movie is not None:
                return movie

    tmdb_id, imdb_id = _identifiers_in(data)
    if tmdb_id is None and not imdb_id:
        return None
    name = data.get("name")
    summary = data.get("summary")
    movie = ensure_movie(
        tmdb_id=tmdb_id,
        imdb_id=imdb_id,
        title=name if isinstance(name, str) else "",
        overview=summary if isinstance(summary, str) else "",
        tmdb_poster_path="",
    )
    for url in _external_urls(data):
        if not (_TMDB_URL_RE.match(url) or _IMDB_URL_RE.match(url)):
            remember_alias(movie, url)
    return movie


def release_date_of(movie: Movie):
    """Return the release date as a date, however the caller assigned it.

    Django keeps whatever was assigned until the row is reloaded, so a movie
    built in memory can still be holding the string it was given.
    """
    value = movie.release_date
    return parse_date(value) if isinstance(value, str) else value


def movie_tag(movie: Movie) -> dict:
    """Return the ``tag`` entry that points a note at the movie it is about.

    A server that knows nothing about movies still renders the note and drops
    this, which is the whole point of putting it in ``tag``.
    """
    release_date = release_date_of(movie)
    year = release_date.year if release_date else None
    return {
        "type": MOVIE_TYPE,
        "href": absolute_url(reverse("movie_details", args=[movie.id])),
        "name": f"{movie.title} ({year})" if year else movie.title,
    }


def movie_ap_object(movie: Movie) -> dict:
    """Return the ActivityStreams representation of a movie this server holds.

    ``imdb`` and ``external_resources`` are spelled the way NeoDB spells them:
    identity is the one thing two catalogues have to agree on, and a private
    vocabulary for it would agree with nobody.
    """
    movie_url = absolute_url(reverse("movie_details", args=[movie.id]))
    external = []
    if movie.tmdb_id is not None:
        external.append({"url": TMDB_URL.format(movie.tmdb_id)})
    if movie.imdb_id:
        external.append({"url": IMDB_URL.format(movie.imdb_id)})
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
            },
        ],
        "id": movie_url,
        "type": MOVIE_TYPE,
        "url": movie_url,
        "name": movie.title,
        "external_resources": external,
    }
    release_date = release_date_of(movie)
    if movie.overview:
        obj["summary"] = movie.overview
    if release_date:
        obj["release_date"] = release_date.isoformat()
    if movie.imdb_id:
        obj["imdb"] = movie.imdb_id
    if movie.tmdb_id is not None:
        obj["tmdb_id"] = movie.tmdb_id
    if movie.poster_url_large:
        obj["image"] = {"type": "Image", "url": movie.poster_url_large}
    return obj


def rating_of(obj: dict) -> float | None:
    """Return the rating a note carries, out of five, or nothing."""
    rating = obj.get("rating")
    if rating is None or isinstance(rating, bool):
        return None
    try:
        rating = float(rating)
    except (TypeError, ValueError):
        return None
    # A peer is free to send anything; a grade outside the scale is not a grade.
    return rating if 0.0 <= rating <= 5.0 else None


def watched_date_of(obj: dict):
    """Return the day a note says the movie was watched on.

    ActivityStreams 2.0 §4.5 types ``startTime`` as a dateTime, but a viewing is
    logged as a day, so both spellings are accepted.
    """
    raw = obj.get("startTime")
    if not isinstance(raw, str) or not raw:
        return None
    moment = parse_datetime(raw)
    if moment is not None:
        return moment.date()
    return parse_date(raw)


def upsert_remote_review(
    remote_actor: FediRemoteActor, obj: dict, *, allow_fetch: bool = True
) -> FediRemoteReview | None:
    """File a peer's viewing under the local movie, or drop it if it is no longer one.

    An edit reaches us as an ``Update`` naming the same object, so the row is
    replaced. An edit that removes both the grade and the text leaves nothing
    worth showing, and the row goes with it.
    """
    ap_id = obj.get("id")
    if not isinstance(ap_id, str) or not ap_id:
        return None

    # Ingestion is where a movie may be fetched: it runs off the request cycle.
    movie = ensure_movie_from_note(obj, allow_fetch=allow_fetch)
    rating = rating_of(obj)
    review = obj.get("review")
    # Kept as the plain text it is sent as, and escaped where it is rendered.
    # Sanitizing it here would store entities that a second escaping shows raw.
    review = review.strip()[:MAX_REVIEW_CHARS] if isinstance(review, str) else ""

    if movie is None or (rating is None and not review):
        FediRemoteReview.objects.filter(ap_id=ap_id).delete()
        return None

    url = obj.get("url")
    published = obj.get("published")
    remote_review, _ = FediRemoteReview.objects.update_or_create(
        ap_id=ap_id,
        defaults={
            "remote_actor": remote_actor,
            "movie": movie,
            "rating": rating,
            "review": review,
            "watched_date": watched_date_of(obj),
            "published": parse_datetime(published) if isinstance(published, str) else None,
            "url": url if isinstance(url, str) else "",
        },
    )
    return remote_review


def forget_remote_review(object_id: str) -> int:
    """Drop the viewing a peer deleted (ActivityPub §6.4)."""
    if not object_id:
        return 0
    removed, _ = FediRemoteReview.objects.filter(ap_id=object_id).delete()
    return removed
