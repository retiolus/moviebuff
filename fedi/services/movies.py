"""Tie a movie a peer talks about to the movie this server holds.

Two instances name the same movie differently — each numbers its own catalogue —
so the only thing they can agree on is an identifier neither of them owns. The
`movie` extension carries those (ActivityStreams 2.0 Core §3.3), and everything
here resolves them to a local :class:`~movies.models.Movie` before a viewing
read from a peer is filed against it.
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
from fedi.models import FediRemoteActor, FediRemoteReview
from fedi.services.credits import credit_names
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
from movies.models import CANONICAL_PROVIDERS, Movie, MovieAlias
from movies.selectors import resolve_movie
from movies.services import remember_external_id

AS2 = "https://www.w3.org/ns/activitystreams"

# ActivityStreams 2.0 Core §3.3: what a note is a record of, said outright.  The
# sentence a note carries says it too, but only in English and only to a reader,
# and a peer should not have to parse prose to know what it is looking at.
ACTION_FIELD = "movieAction"
WATCHED = "watched"
# A run under way. A film never reaches it — it has no middle — but a series does,
# and it is a shelf of its own here as at home: a series is only watched once
# every episode the catalogue announces has been seen.
WATCHING = "watching"
WATCHLIST = "watchlist"
KNOWN_ACTIONS = frozenset({WATCHED, WATCHING, WATCHLIST})

# The same standing in the two vocabularies this server speaks at once: its own,
# which every MovieBuff peer already reads, and the shelf words a catalogue
# reads. One table for the two, so a note cannot say one thing in the field
# above and another in the piece beside it.
ACTION_TO_WIRE = {WATCHED: WIRE_COMPLETE, WATCHLIST: WIRE_WISHLIST}

# Where a movie is catalogued outside the Fediverse lives in one table for both
# directions — see :mod:`moviebuff.catalogues`. Every catalogue in it is written
# into what this server publishes and read back out of what a peer publishes, so
# a film is recognised by any of its ids rather than only by TMDB's.

# What leaves the question of which title a note names open, rather than answered.
TITLE_UNANSWERED = (TmdbUnavailable, PeerUnavailable)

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

    The address the note points at is paired with a film its own numbers named
    only when it is on the note's own server: another server's address is that
    server's to pair, and the first to claim one would keep it. Only ingestion
    pairs it, once the note is proved its sender's: a page also draws posts whose
    address nobody checked, and the note's own word for where it lives is then
    worth nothing. Raises one of :data:`TITLE_UNANSWERED` when the answer waits on
    a TMDB or a server that could not give it.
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

    ActivityStreams 2.0 Core §3.3 allows objects to be extended with
    non-standard properties such as ``movie``. Any catalogue id the extension
    carries is read, and the film is looked up under all of them before one is
    catalogued — a peer naming a film by an id this server already holds must
    reach the film it holds, not a second copy of it. A film not held here is
    catalogued only as TMDB vouches for it, and only where fetching is allowed;
    the other ids are filed under the film there too, and nowhere else, for the
    reason the address is paired only there. What a held film lacks is filled in
    from TMDB there too: a page drawing a post must not call TMDB, nor call it
    again for each card naming a film TMDB has no poster for.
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

    An id only another server filed names nothing here. Anybody a note reaches
    can file any number under any film, so on that word an honest account's rating
    and words would land on whichever film claimed the number first, and stay
    there; a title with no better name waits unfiled, as any unknown title does.
    """
    movie = _resolve_any(ids, believe_peers=False)
    if movie is None and allow_fetch:
        movie = _vouched_for_by_tmdb(ids)
    return movie


def enrich_from_tmdb(movie: Movie) -> Movie:
    """Fill in from TMDB what the payload a film arrived in did not say.

    A peer's document names the film; it does not describe it the way this
    catalogue describes one, and a film with no poster and no date is a film
    that draws as a grey rectangle on every page it appears on. Only empty
    fields are filled, and a film with no TMDB id is returned as it stands —
    there is nothing to ask.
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

    A note that puts no work in ``tag`` at all may still name one in its pieces,
    and that address is read the same way. A note whose ``tag`` names a work of
    another kind is left alone: its pieces regard a show, and a show resolved as
    a film would catalogue a second film that nobody watched.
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

    Fetching raises :class:`PeerUnavailable` when the address's server could not say.
    ``named_from`` is the note naming it, see :func:`fedi.utils.fetch_ap_object`.
    """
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
    data = fetch_ap_object(reference, raise_unavailable=True, named_from=named_from)
    if not isinstance(data, dict):
        return None
    # A document is only allowed to speak for the address it was fetched from.
    if data.get("id") != reference:
        return None
    # An address read off a piece says nothing about what stands at it, so what
    # stands there says it. A catalogue holds more kinds of thing than this one
    # does — books, records, games — and none of them is a film however many
    # identifiers it carries.
    if data.get("type") != MOVIE_TYPE:
        return None
    return movie_from_catalogue_object(data, fetched_from=reference)


def _ids_in(data: dict) -> dict:
    """Return every catalogue id an object carries, as provider to value.

    Both ways they travel: spelled outright, the way a MovieBuff server writes
    its own, and spelled as addresses in ``external_resources``, the way NeoDB
    writes them. The outright fields win where the two disagree — they are what
    the peer says about its film, rather than what an address it republished from
    somewhere else happens to say.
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

    The order is the catalogue table's own, which puts the anchors this server
    holds on the row itself ahead of the secondary ids — so a provider added
    there is tried here without anybody having to remember to say so twice.

    A bag naming two different films is not merged on a peer's say-so. A merge
    deletes a row, and a stale or mistaken id in somebody else's payload is not
    grounds for that: the surest id wins, and the disagreement is left for this
    server's own catalogue work to settle.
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

    The anchors are skipped — they live on the film's own row, and the service
    refuses them here. Filed as a peer's word, which is the weakest standing
    there is: it says nothing of what a publication is about, is only ever shown
    to a person to check, and is displaced without ceremony by TMDB or by a
    correspondence table that says otherwise.
    """
    for provider, value in ids.items():
        if provider not in CANONICAL_PROVIDERS:
            remember_external_id(movie, provider, value, source=SOURCE_PEER)


def movie_from_catalogue_object(data: dict, *, fetched_from: str = "") -> Movie | None:
    """Return the local movie a peer's catalogue object describes.

    A peer republishes the addresses it already pairs with the movie, so one of
    them may be this server's own page — which settles the question without
    matching identifiers at all.

    A document says whatever its server wrote. A film it names that is not held
    here is catalogued only once TMDB answers for it, and as TMDB describes it,
    never under the title the document gives. The address it was fetched from
    names the film, and of the addresses it lists, only those on that server are
    remembered as naming it too: another server's address is that server's to
    pair, and the first to claim one would keep it. Raises
    :class:`TmdbUnavailable` when TMDB could not answer.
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
        # A catalogue address is an id, already filed as one; only an address
        # that names no catalogue is a peer's own page worth remembering.
        if home and _host(url) == home and not ids_in(MOVIE, [url]):
            remember_alias(movie, url)
    return enrich_from_tmdb(movie)


def film_on_a_peers_word(data: dict) -> Movie | None:
    """Return the film only another server's filed id says a document describes.

    For a person looking for a title, who sees what opens and can tell: nothing
    is paired, filed or published on this, unlike :func:`movie_from_catalogue_object`.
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

    ``None`` when TMDB says it holds no such film; :class:`TmdbUnavailable` when
    it could not say.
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
        # A ``requests`` error quotes the address, and TMDB's key travels in the
        # address: neither its text nor its chain may reach a worker's log.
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


def movie_ids(movie: Movie) -> dict:
    """Every catalogue id this server publishes for a film, anchors first.

    The anchors are read off the row and the rest out of the secondary table, in
    the one order that matters: an anchor already on the row is never overridden
    by a stray secondary row claiming to be one.
    """
    ids = {}
    if movie.tmdb_id is not None:
        ids["tmdb"] = movie.tmdb_id
    if movie.imdb_id:
        ids["imdb"] = movie.imdb_id
    for external in sorted(movie.external_ids.all(), key=lambda row: source_rank(row.source)):
        # Only a catalogue with an address: the rest are kept to recognise the
        # film by here, and are nobody else's business. And never a peer's word,
        # which is believed here but is not this server's to repeat: a catalogue
        # that files titles by these ids would take one peer's mistake for ours.
        if external.provider in CATALOGUES[MOVIE] and external.source != SOURCE_PEER:
            ids.setdefault(external.provider, external.value)
    return ids


def movie_ap_object(movie: Movie) -> dict:
    """Return the ActivityStreams representation of a movie this server holds.

    ``imdb`` and ``external_resources`` are spelled the way NeoDB spells them:
    identity is the one thing two catalogues have to agree on, and a private
    vocabulary for it would agree with nobody.

    The poster is named twice for the same reason — ``image`` for a reader of
    ActivityStreams, ``cover_image_url`` for a catalogue — and neither spelling
    is the private one.

    Every catalogue id this server holds goes into ``external_resources``, not
    only TMDB's and IMDb's. A peer that knows the film under one of the others —
    an anime numbered on MyAnimeList but absent from TMDB, say — recognises it
    from the one address it does hold, and the two servers agree on a film
    neither could have named through TMDB alone.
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
    # The title again, labelled with its language, as the series' document does.
    # A catalogue keeps no bare title — the plain one is left out of its copy
    # list on purpose — so a film it cannot match against something it already
    # holds is stored with none. Rare for a film, since almost every one carries
    # an address the other catalogue recognises, and exactly the case that has
    # nowhere else to turn when it happens.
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
        # The same poster twice, because the two readers of this document look
        # in different places: an ActivityStreams reader wants an ``Image``
        # object, a catalogue reads a bare address off ``cover_image_url``, and
        # a film imported without its poster is a film nobody recognises.
        obj["image"] = {"type": "Image", "url": movie.poster_url_large}
        obj["cover_image_url"] = movie.poster_url_large
    obj.update(credit_names(movie))
    return obj


def rating_of(obj: dict) -> float | None:
    """Return the rating a note carries, out of five, or nothing.

    A MovieBuff peer grades outright, on the scale this server stores. A
    catalogue peer grades in a ``Rating`` piece instead, on whatever scale that
    piece declares, and it is rescaled from those bounds — an 8 out of 10 read
    as an 8 out of 5 is not a grade at all, which is why it used to be dropped.
    """
    rating = obj.get("rating")
    if rating is not None and not isinstance(rating, bool):
        try:
            rating = float(rating)
        except (TypeError, ValueError):
            rating = None
        # A peer is free to send anything; a grade outside the scale is not one,
        # and a note that graded off-scale may still have said it properly in a
        # piece beside it.
        if rating is not None and RATING_UNSCALED_WORST <= rating <= RATING_BEST:
            return rating
    return mark_in(obj).rating


def review_of(obj: dict) -> str:
    """Return the text a note carries, as the plain text this server keeps.

    Said outright by a MovieBuff peer and in a ``Comment`` piece by a catalogue
    one. Kept as text and escaped where it is rendered: sanitizing it here would
    store entities that a second escaping shows raw.
    """
    review = obj.get("review")
    if not isinstance(review, str) or not review.strip():
        review = mark_in(obj).review
    return review.strip()[:MAX_REVIEW_CHARS]


def watched_date_of(obj: dict):
    """Return the day a note says the movie was watched on.

    ActivityStreams 2.0 §4.5 types ``startTime`` as a dateTime, but a viewing is
    logged as a day, so both spellings are accepted.
    """
    raw = obj.get("startTime")
    if not isinstance(raw, str) or not raw:
        return None
    try:
        moment = parse_datetime(raw)
        return moment.date() if moment is not None else parse_date(raw)
    except ValueError:
        return None


def upsert_remote_review(
    remote_actor: FediRemoteActor, obj: dict, *, allow_fetch: bool = True
) -> FediRemoteReview | None:
    """File a peer's viewing under the local movie, or drop it if it is no longer one.

    An edit reaches us as an ``Update`` naming the same object, so the row is
    replaced. An edit that removes both the grade and the text leaves nothing
    worth showing, and the row goes with it. Raises one of
    :data:`TITLE_UNANSWERED`, touching nothing, when the film waits on a TMDB or a
    server that could not answer.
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

    Scoped to the sender: a signature says who sent the ``Delete``, not that
    the post it names is theirs to take down.
    """
    if not object_id:
        return 0
    removed, _ = FediRemoteReview.objects.filter(
        remote_actor_id__in=actor_spellings(remote_actor_id), ap_id=object_id
    ).delete()
    return removed
