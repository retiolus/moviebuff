"""What an address pasted into the search field opens here: a post, an account, a film or a series.

Fetched only when unrecognised, bounded by :data:`FETCH_RATELIMIT`.
"""

from __future__ import annotations

from urllib.parse import urlparse

from django.conf import settings
from django.contrib.auth.base_user import AbstractBaseUser
from django.contrib.auth.models import AnonymousUser
from django.db.models import Q
from django.urls import Resolver404, resolve, reverse

from connectors.tmdb_connector import TmdbUnavailable
from fedi.answers import absorb_answered_note, keep_fetched_note, note_in
from fedi.models import FediRemoteActor, server_of
from fedi.selectors import post_page_for
from fedi.services.domains import is_suspended
from fedi.services.movies import film_on_a_peers_word, movie_from_catalogue_object
from fedi.services.pieces import MOVIE_TYPE, TVSHOW_TYPE, type_of
from fedi.services.remote_sync import remember_actor
from fedi.services.tv import TYPE_LEVELS, subject_from_catalogue_object
from fedi.utils import (
    HttpSignatureError,
    address_in,
    fetch_actor,
    fetch_ap_object,
    is_actor_type,
)
from fedi.utils_remote import (
    address_spellings,
    is_local_iri,
    local_movie,
    local_movie_id,
    remote_profile_url,
)
from moviebuff.catalogues import CATALOGUES, MOVIE, TV, ids_in
from moviebuff.throttle import within_budget
from movies.models import Movie, MovieAlias
from movies.selectors import resolve_movie
from tv.models import TvAlias
from tv.selectors import resolve_subject
from tv.utils_remote import local_tv_subject

# Cold lookups per client per minute; links resolved from our own tables are not counted.
FETCH_RATELIMIT = 10


def may_ask(ip: str) -> bool:
    """Whether this client may set off another lookup that leaves this server.

    The window and the no-address rule are :func:`moviebuff.throttle.within_budget`'s.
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

    ``may_catalogue`` allows reading an unheld TMDB address (not for visitors).
    """
    page = post_page_for(text, reader=reader)
    if page:
        return page
    spellings = address_spellings(text)
    if not spellings:
        return None
    account = _account_known_here(spellings)
    if account:
        return account
    title = _known_here(spellings) or _by_catalogue_number(spellings, may_catalogue)
    if title is None and not may_catalogue:
        return _door_by_tmdb_number(spellings)
    if title is None and allow_fetch and may_ask(client_ip):
        return _asked_for(spellings, reader)
    return title.get_absolute_url() if title is not None else None


def _account_known_here(spellings: list[str]) -> str | None:
    """Return the page of an account kept here, ours or a peer's, that those addresses name."""
    here = urlparse(settings.ACTIVITYPUB_DOMAIN).hostname
    for url in spellings:
        parsed = urlparse(url)
        if parsed.hostname != here:
            continue
        try:
            match = resolve(parsed.path)
        except Resolver404:
            continue
        if match.url_name == "actor":
            return parsed.path
    for actor in FediRemoteActor.objects.filter(Q(id__in=spellings) | Q(profile_url__in=spellings)):
        if not is_suspended(actor.id) and (page := remote_profile_url(actor.host, actor.username)):
            return page
    return None


def _account_page(data: dict, fetched_from: str) -> str | None:
    """Return the page here of the account ``data`` says it is, read again from its own address."""
    actor_id = data.get("id")
    if not isinstance(actor_id, str):
        return None
    if urlparse(actor_id).hostname != urlparse(fetched_from).hostname:
        return None
    try:
        actor = remember_actor(actor_id, fetch_actor(actor_id))
    except HttpSignatureError:
        return None
    return remote_profile_url(actor.host, actor.username) if actor is not None else None


def _post_page(data: dict, fetched_from: str, reader) -> str | None:
    """Return the page here of the peer's post ``data`` is, kept for ``reader`` to answer.

    A post's page elsewhere answers with the post at its own address: that one is read again.
    """
    note_id = address_in(note_in(data).get("id"))
    if not note_id or is_local_iri(note_id) or server_of(note_id) != server_of(fetched_from):
        return None
    if note_id == fetched_from:
        keep_fetched_note(note_id, data, opened=True)
    else:
        absorb_answered_note(note_id, named_from=fetched_from, opened=True)
    return post_page_for(note_id, reader=reader)


def _door_by_tmdb_number(spellings: list[str]) -> str | None:
    """The address that opens the title a TMDB address names, once it may be read (a reader who
    may not signs in first).
    """
    if tmdb_id := ids_in(MOVIE, spellings).get("tmdb"):
        return reverse("handle_movie_redirect", args=[tmdb_id])
    if tmdb_id := ids_in(TV, spellings).get("tmdb"):
        return reverse("tv_tmdb_redirect", args=[tmdb_id])
    return None


def _known_here(spellings: list[str]):
    """Return the title one of those addresses already names on this server, asking nobody.

    Our own page for it, or an address a peer's page was paired with earlier.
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

    IMDb numbers films and series in one sequence: held titles are tried under both kinds.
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


def _asked_for(spellings: list[str], reader) -> str | None:
    """Return the page of the account, post or title standing at that address, by its own server.

    Catalogues hold books too: what stands there must say it is a film or a series.
    """
    for url in _worth_asking(spellings):
        data = fetch_ap_object(url)
        if not isinstance(data, dict):
            continue
        # A profile page answers with its account, whose address is spelled otherwise.
        if is_actor_type(data.get("type")):
            return _account_page(data, url)
        if note_in(data) is not None:
            return _post_page(data, url, reader)
        # A document is only allowed to speak for the address it was fetched from, whichever of
        # that address's spellings it writes it in.
        if data.get("id") not in spellings:
            continue
        kind = type_of(data)
        if kind == MOVIE_TYPE:
            title = _film_described_by(data, fetched_from=url)
        elif kind in TYPE_LEVELS:
            title = _series_described_by(data)
        else:
            continue
        return title.get_absolute_url() if title is not None else None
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
