"""What an address pasted into the search field opens here.

A link is the one name a post or a title has that survives being handed to
somebody else: it is what a reader copies out of the server they are on and
sends to a friend on another. Turning such an address back into a page here is
this module's whole job — the post it names, or the film or the series it names
— so that pasting a link lands where the link pointed rather than searching a
catalogue for a film called ``https``.

The order is cheapest first, and the network is last. A post already received,
a page of ours, a pairing already worked out and a catalogue number legible in
the address itself are all answered out of this server's own tables. Only an
address none of that recognises is asked what stands at it, under the bounds
:func:`fedi.utils.fetch_ap_object` sets and no more often than
:data:`FETCH_RATELIMIT` allows, because a search box that reaches out is a
search box somebody else can point at a third party.
"""

from __future__ import annotations

from django.contrib.auth.base_user import AbstractBaseUser
from django.contrib.auth.models import AnonymousUser
from django.urls import reverse

from connectors.tmdb_connector import TmdbUnavailable
from fedi.selectors import post_page_for
from fedi.services.movies import film_on_a_peers_word, movie_from_catalogue_object
from fedi.services.pieces import MOVIE_TYPE, TVSHOW_TYPE, type_of
from fedi.services.tv import TYPE_LEVELS, subject_from_catalogue_object
from fedi.utils import fetch_ap_object
from fedi.utils_remote import address_spellings, local_movie, local_movie_id
from moviebuff.catalogues import CATALOGUES, MOVIE, TV, ids_in
from moviebuff.throttle import within_budget
from movies.models import Movie, MovieAlias
from movies.selectors import resolve_movie
from tv.models import TvAlias
from tv.selectors import resolve_subject
from tv.utils_remote import local_tv_subject

# How many cold lookups one client may set off in a minute. A link that
# resolves out of this server's own tables costs nothing and is not counted;
# this bounds only the ones that leave the building.
FETCH_RATELIMIT = 10


def may_ask(ip: str) -> bool:
    """Whether this client may set off another lookup that leaves this server.

    The window, and the rule that a request carrying no address is let through
    rather than refused, are :func:`moviebuff.throttle.within_budget`'s and are
    stated once there. What is left here is what a cold lookup is counted per
    and how many of them a client gets.
    """
    return within_budget("links:fetch", ip, FETCH_RATELIMIT)


def page_for_address(
    text: str,
    *,
    reader: AbstractBaseUser | AnonymousUser | None,
    client_ip: str = "",
    allow_fetch: bool = True,
    may_catalogue: bool = True,
) -> str | None:
    """Return the page here that a pasted address opens for ``reader``, or ``None``.

    ``allow_fetch`` is what separates an address somebody meant as an address
    from a title that happens to look like one: a link pasted whole is worth
    asking a stranger's server about, a few words with a dot in them are not.
    ``may_catalogue`` says whether a TMDB address this server does not hold may
    be read from TMDB, which a visitor's may not.
    """
    page = post_page_for(text, reader=reader)
    if page:
        return page
    spellings = address_spellings(text)
    if not spellings:
        return None
    title = _known_here(spellings) or _by_catalogue_number(spellings, may_catalogue)
    if title is None and not may_catalogue:
        return _door_by_tmdb_number(spellings)
    if title is None and allow_fetch and may_ask(client_ip):
        title = _asked_for(spellings)
    return title.get_absolute_url() if title is not None else None


def _door_by_tmdb_number(spellings: list[str]) -> str | None:
    """The address that opens the title a TMDB address names, once it may be read.

    For a reader who may not have it read now: the door asks them to sign in, and
    opens it after.
    """
    if tmdb_id := ids_in(MOVIE, spellings).get("tmdb"):
        return reverse("handle_movie_redirect", args=[tmdb_id])
    if tmdb_id := ids_in(TV, spellings).get("tmdb"):
        return reverse("tv_tmdb_redirect", args=[tmdb_id])
    return None


def _known_here(spellings: list[str]):
    """Return the title one of those addresses already names on this server.

    Our own page for it, or an address a peer's page was paired with the last
    time one of its entries came through. Both are settled without asking anybody
    anything.
    """
    for url in spellings:
        movie = local_movie(local_movie_id(url))
        if movie is not None:
            return movie
        subject = local_tv_subject(url)
        if subject is not None:
            return subject
    alias = MovieAlias.objects.filter(url__in=spellings).select_related("movie").first()
    if alias is not None:
        return alias.movie
    tv_alias = TvAlias.objects.filter(url__in=spellings).first()
    return tv_alias.subject if tv_alias is not None else None


def _by_catalogue_number(spellings: list[str], may_catalogue: bool):
    """Return the title a catalogue's own address names, without asking anyone.

    A TMDB, IMDb or Trakt address carries the number this server files a title
    under (see :mod:`moviebuff.catalogues`), so it is read straight out of the
    address. What is held here is looked for under every one of those numbers
    first, because IMDb numbers a film and a series in a single sequence and
    such an address says nothing about which of the two it is.

    Only TMDB's numbering separates them outright, so only a TMDB address is
    allowed to catalogue a title this server has never held. A number that could
    name either is left unresolved rather than made to name the wrong thing.
    """
    movie_ids = ids_in(MOVIE, spellings)
    tv_ids = ids_in(TV, spellings)
    for provider in CATALOGUES[MOVIE]:
        movie = resolve_movie(provider, movie_ids.get(provider))
        if movie is not None:
            return movie
    for provider in CATALOGUES[TV]:
        subject = resolve_subject(provider, tv_ids.get(provider))
        if subject is not None:
            return subject
    if not may_catalogue:
        return None
    resources = [{"url": url} for url in spellings]
    if movie_ids.get("tmdb"):
        return _film_described_by({"external_resources": resources})
    if tv_ids.get("tmdb"):
        return _series_described_by({"type": TVSHOW_TYPE, "external_resources": resources})
    return None


def _asked_for(spellings: list[str]):
    """Return the title standing at that address, according to its own server.

    A catalogue describes what it holds in the same document a MovieBuff server
    reads a peer's entry against, so the answer is resolved through exactly the
    path an entry arriving from that catalogue would take — the addresses it lists
    for the same work, and the numbers legible in them.

    A catalogue holds more kinds of thing than this one does — books, records,
    games — and none of them is a film however many identifiers it carries, so
    what stands there has to say that it is a film or a series. Two spellings
    are tried at most: the address as it was pasted, and the tidiest way of
    writing it, because a catalogue serves a work under one of the two and
    answers for the other with a name rather than a redirect often enough.
    """
    for url in _worth_asking(spellings):
        data = fetch_ap_object(url)
        if not isinstance(data, dict):
            continue
        # A document is only allowed to speak for the address it was fetched
        # from, whichever of that address's spellings it writes it in.
        if data.get("id") not in spellings:
            continue
        kind = type_of(data)
        if kind == MOVIE_TYPE:
            return _film_described_by(data, fetched_from=url)
        if kind in TYPE_LEVELS:
            return _series_described_by(data)
    return None


def _worth_asking(spellings: list[str]) -> list[str]:
    """The address as it was given, then the tidiest way of writing it."""
    given = spellings[0]
    tidy = given.split("?", 1)[0].rstrip("/")
    return [given] if tidy in ("", given) else [given, tidy]


def _film_described_by(data: dict, *, fetched_from: str = "") -> Movie | None:
    """The film ``data`` names, or ``None`` while TMDB cannot vouch for one."""
    try:
        movie = movie_from_catalogue_object(data, fetched_from=fetched_from)
    except TmdbUnavailable:
        return None
    return movie or film_on_a_peers_word(data)


def _series_described_by(data: dict):
    """The series or season ``data`` names, or ``None`` while TMDB cannot answer for one."""
    try:
        return subject_from_catalogue_object(data)
    except TmdbUnavailable:
        return None
