"""A member's Plex account, told where to send its webhooks, and what those name.

The token a PIN gives never touches the database: :func:`apply` holds it for three calls.
"""

from __future__ import annotations

import json
import logging
from datetime import timedelta
from urllib.parse import urlencode, urlsplit

import requests
from django.conf import settings
from django.urls import reverse
from django.utils import timezone
from django.utils.crypto import constant_time_compare, salted_hmac

from connectors.media_server import Refusal, UnreachableServer
from connectors.plex_connector import PlexAccount, auth_url
from connectors.tmdb_connector import TMDbConnector, knows_no_such_title
from imports.plex import HANDSHAKE_TIMEOUT
from movies.models import PROVIDER_IMDB as FILM_IMDB
from movies.selectors import resolve_movie
from tv.models import PROVIDER_IMDB as SHOW_IMDB
from tv.models import PROVIDER_TVDB as SHOW_TVDB
from tv.models import TvShow
from tv.selectors import resolve_subject

from .models import MediaServerConnection

logger = logging.getLogger(__name__)

# How long Plex keeps a PIN open (``expiresIn``, read on 2026-11-11).
PIN_LIFETIME = timedelta(minutes=30)

# Inside the PIN's life, so Plex still hands over the token of a member who never came back.
LAST_LOOK = PIN_LIFETIME - timedelta(minutes=2)

# A second press within this reuses the PIN: another's token would be left for nobody to end.
REUSE = timedelta(minutes=20)

# The catalogue numbers a series can be found by here.
# A series' numbers other than TMDB's: as this catalogue files them, and as TMDB names them.
SHOWS = (("tvdb", SHOW_TVDB), ("imdb", SHOW_IMDB))
SERIES_SOURCES = (("tvdb", "tvdb_id"), ("imdb", "imdb_id"))

# An episode's own numbers TMDB can say the series of, as TMDB names their source.
EPISODE_SOURCES = (("tvdb", "tvdb_id"), ("imdb", "imdb_id"))

# How many series of an episode's series' name are opened to look for it.
NAMESAKES = 5


class NoWebhooks(UnreachableServer):
    """The account has no Plex Pass, so Plex keeps no webhooks for it."""


class NothingToSpend(Exception):
    """The PIN is not on the row any more: another run took it, or a new one replaced it."""


def client_id_for(user) -> str:
    """The name Plex lists this server's link under among the member's devices.

    Not the import's: ending a token removes its device, which the import may be reading with.
    """
    return salted_hmac("connections.plex.client", str(user.pk)).hexdigest()[:32]


def _account(user, token="", *, timeout=None) -> PlexAccount:
    return PlexAccount(client_id_for(user), token, device=settings.DOMAIN_NAME, timeout=timeout)


def hook_url(connection) -> str:
    """The address Plex is given for this connection."""
    return f"https://{settings.DOMAIN_NAME}{reverse('connection_hook', args=[connection.secret])}"


def is_ours(url: str) -> bool:
    """Whether a webhook address is one of this server's, whichever connection it was for."""
    parts = urlsplit(url)
    hooks = reverse("connection_hook", args=["-"]).removesuffix("-/")
    return parts.hostname == settings.DOMAIN_NAME and parts.path.startswith(hooks)


def open_sign_in(
    connection, *, back: str, leaving: bool = False, opened: tuple[str, str] | None = None
) -> tuple[str, bool]:
    """Return where the member approves a PIN for this connection, and whether it is new.

    A PIN still open is reused: one approved and left behind would mint a token nothing ends.
    """
    fresh = not (
        connection.pull_secret
        and connection.pull_code
        and connection.pull_code_at is not None
        and timezone.now() - connection.pull_code_at < REUSE
    )
    if fresh:
        let_go(connection)
        pin_id, code = opened or _account(connection.user, timeout=HANDSHAKE_TIMEOUT).open_pin()
        connection.pull_secret = pin_id
        connection.pull_code = code[:32]
        connection.pull_code_at = timezone.now()
    connection.pull_started_at = None
    connection.pull_error = ""
    connection.leaving = leaving
    connection.save(
        update_fields=[
            "pull_secret",
            "pull_code",
            "pull_code_at",
            "pull_started_at",
            "pull_error",
            "leaving",
            "updated_at",
        ]
    )
    forward = f"{back}?{urlencode({'n': _check(connection)})}"
    address = auth_url(client_id_for(connection.user), connection.pull_code, forward_url=forward)
    return address, fresh


def let_go(connection) -> None:
    """End the PIN the row holds while Plex still keeps it: approved, its token would outlive it.

    For a PIN about to be replaced or a connection about to go, whose last look will not come.
    """
    if not connection.pull_secret or connection.pull_code_at is None:
        return
    if timezone.now() - connection.pull_code_at >= PIN_LIFETIME:
        return
    try:
        token = read_pin(connection)
        if token:
            end(connection, token)
    except UnreachableServer as error:
        logger.warning("A Plex sign-in could not be ended: %s", type(error).__name__)


def back_path(connection) -> str:
    """The page Plex sends the member back to, with the check only that PIN has."""
    path = reverse("plex_back", args=[connection.pk])
    return f"{path}?{urlencode({'n': _check(connection)})}"


def came_back_from_plex(connection, check: str) -> bool:
    """Whether the page was reached from the PIN's own sign-in, and not from a link elsewhere.

    The return is a GET: a stranger's image tag could otherwise spoil the member's sign-in.
    """
    return bool(connection.pull_secret) and constant_time_compare(check, _check(connection))


def _check(connection) -> str:
    return salted_hmac(
        "connections.plex.back", f"{connection.pk}:{connection.pull_secret}"
    ).hexdigest()[:32]


def arm(connection) -> bool:
    """Say a worker is on its way to the PIN. False if there is none, or one already is."""
    return bool(
        MediaServerConnection.objects.filter(pk=connection.pk, pull_started_at=None)
        .exclude(pull_secret="")
        .update(pull_started_at=timezone.now(), updated_at=timezone.now())
    )


def read_pin(connection) -> str:
    """Return the token the PIN carries once approved, or ``""``; Plex hands it over once."""
    return _account(connection.user, timeout=HANDSHAKE_TIMEOUT).pin_token(connection.pull_secret)


def spend(connection) -> None:
    """Take the PIN off the row, so that only one run uses what it gave."""
    taken = (
        MediaServerConnection.objects.filter(pk=connection.pk, pull_secret=connection.pull_secret)
        .exclude(pull_secret="")
        .update(pull_secret="", updated_at=timezone.now())
    )
    if not taken:
        raise NothingToSpend


def apply(connection, token: str) -> None:
    """Put this connection's address on the account's webhooks, or take it off; end the token.

    Every address of this server's is replaced: one left by a deleted connection answers nothing.
    """
    holder = _account(connection.user, token, timeout=HANDSHAKE_TIMEOUT)
    try:
        account = None if connection.leaving else holder.holder()
        if account is not None and not account["webhooks"]:
            raise NoWebhooks(Refusal.NO_PLEX_PASS)
        current = holder.webhooks()
        kept = [url for url in current if not is_ours(url)]
        if account is None:
            if kept != current:
                holder.set_webhooks(kept)
            connection.delete()
            return
        holder.set_webhooks([*kept, hook_url(connection)])
        connection.remote_user_id = account["id"][:64]
        connection.remote_user_name = account["name"]
        connection.save(update_fields=["remote_user_id", "remote_user_name", "updated_at"])
    finally:
        holder.sign_out()


def end(connection, token: str) -> None:
    """End a token nothing is going to be written with."""
    _account(connection.user, token, timeout=HANDSHAKE_TIMEOUT).sign_out()


def finish(connection, *, error: str = "") -> None:
    """Take the sign-in off the row however it went, keeping only why it stopped.

    Only the sign-in ``connection`` was read with: one opened since is left alone.
    """
    _same_sign_in(connection).update(
        pull_secret="",
        pull_code="",
        pull_code_at=None,
        pull_started_at=None,
        pull_error=error,
        leaving=False,
        updated_at=timezone.now(),
    )


def wait_on(connection, *, error: str) -> None:
    """Say the return came before the approval, and leave the PIN to its last look."""
    _same_sign_in(connection).update(
        pull_started_at=None, pull_error=error, updated_at=timezone.now()
    )


def _same_sign_in(connection):
    return MediaServerConnection.objects.filter(
        pk=connection.pk, pull_code_at=connection.pull_code_at
    )


def complete(event) -> None:
    """Find on TMDB the film or the episode's series an event names by other numbers, and keep it.

    Plex's older agents name a film by IMDb alone and a series by TheTVDB alone; Plex's catalogue
    refuses a hosting provider's address without a token (seen on 2026-11-11).
    """
    try:
        said = json.loads(event.body)
    except ValueError:
        return
    item = said.get("item") if isinstance(said, dict) else None
    if not isinstance(item, dict):
        return
    if item.get("type") == "Movie":
        found = _film_numbered(item.get("provider_ids"))
    elif item.get("type") == "Episode":
        found = _series_numbered(item)
    else:
        return
    if found:
        event.body = json.dumps(said)
        event.save(update_fields=["body", "updated_at"])


def _film_numbered(ids) -> bool:
    """Give a film named by IMDb alone TMDB's number, unless it is catalogued here already."""
    if not isinstance(ids, dict) or ids.get("tmdb") or not ids.get("imdb"):
        return False
    if resolve_movie(FILM_IMDB, ids["imdb"]) is not None:
        return False
    tmdb_id = _connector().find_tmdb_id(str(ids["imdb"]), "imdb_id", True)
    if tmdb_id:
        ids["tmdb"] = str(tmdb_id)
    return bool(tmdb_id)


def _series_numbered(item) -> bool:
    """Give an episode's series TMDB's number: by the episode's own numbers, the series' others,
    or its name.
    """
    series = item.get("series")
    if not isinstance(series, dict):
        return False
    ids = series.get("provider_ids")
    own = item.get("provider_ids")
    if not isinstance(ids, dict) or not isinstance(own, dict) or ids.get("tmdb"):
        return False
    if any(isinstance(resolve_subject(provider, ids.get(key)), TvShow) for key, provider in SHOWS):
        return False
    connector = _connector()
    place = _place_by_episode_numbers(connector, own)
    if place:
        # TMDB's own numbers for the episode: a library ordered otherwise numbers it differently.
        show, item["season"], item["episode"] = place
    else:
        show = _series_by_numbers(connector, ids) or _series_holding(connector, item, series)
    if show:
        ids["tmdb"] = str(show)
    return bool(show)


def _series_by_numbers(connector, ids) -> int | None:
    for key, source in SERIES_SOURCES:
        if ids.get(key):
            found = connector.find_tmdb_id(str(ids[key]), source, False)
            if found:
                return found
    return None


def _connector() -> TMDbConnector:
    return TMDbConnector(api_key=settings.TMDB_API_KEY)


def _place_by_episode_numbers(connector, own) -> tuple[int, int, int] | None:
    for provider, source in EPISODE_SOURCES:
        if own.get(provider):
            place = connector.find_episode(str(own[provider]), source)
            if place:
                return place
    return None


def _series_holding(connector, item, series) -> int | None:
    """The series of ``series``' name whose episode at ``item``'s place is TMDB's ``item``."""
    episode_id = str(item["provider_ids"].get("tmdb") or "")
    name = series.get("name")
    place = (item.get("season"), item.get("episode"))
    if not episode_id or not name or not all(isinstance(n, int) for n in place):
        return None
    for found in connector.search_tv(name)[:NAMESAKES]:
        try:
            episode = connector.get_tv_episode_details(found["id"], *place)
        except requests.HTTPError as error:
            if knows_no_such_title(error):
                continue
            raise
        if str(episode.get("id")) == episode_id:
            return found["id"]
    return None
