"""Signing a member in to Plex, and reading their history off it into an import.

The token opens the whole account: it is ended when the worker is done, or at the deadline.
"""

from __future__ import annotations

import json
import logging
import re
import time
from io import BytesIO

from django.conf import settings
from django.db import transaction
from django.utils import timezone
from django.utils.crypto import salted_hmac
from django.utils.translation import gettext as _

from connectors.media_server import Refusal, UnreachableServer
from connectors.plex_connector import (
    CONNECT_TIMEOUT,
    ITEM_CAP,
    Budget,
    PlexAccount,
    auth_url,
    read_server,
)
from imports.models import ImportJob, PlexSignIn
from imports.selectors import plex_sign_in, unfinished_job
from imports.services import UnreadableExport, start
from users.guests import is_guest

# A call made inside the member's own request.
HANDSHAKE_TIMEOUT = (CONNECT_TIMEOUT, 5)

# A whole reading, well inside the half hour after which the panel calls it lost.
READ_SECONDS = 20 * 60

logger = logging.getLogger(__name__)


# A PIN opened in the member's browser: Plex's number, and its code (25 characters when strong).
_PIN_ID = re.compile(r"[0-9]{1,20}")
_PIN_CODE = re.compile(r"[a-z0-9]{1,32}")

# What a line of ``missed`` names when it is not a server.
WATCHLIST = ""
ACCOUNT = ":account"
CATALOGUE = ":catalogue"


class NothingRead(UnreachableServer):
    """Nothing the member chose could be read; ``missed`` says what and why."""

    def __init__(self, missed):
        first = missed[0][1] if missed else UnreachableServer(Refusal.NOTHING_CHOSEN)
        super().__init__(first.reason, host=first.host, status=first.status)
        self.missed = missed


class NothingArmed(Exception):
    """The PIN a reading needed is not on the row any more: another run took it."""


def client_id_for(user) -> str:
    """The name Plex lists this server under among the member's devices: stable, and keyed.

    It travels to friends' servers too, so it must not say which account here it is.
    """
    return client_id_named(user.username) if is_guest(user) else _keyed(str(user.pk))


def client_id_named(guest_name: str) -> str:
    """The client a guest account of that name signs in as, known before the account is made."""
    return _keyed(guest_name)


def _keyed(value: str) -> str:
    return salted_hmac("imports.plex.client", value).hexdigest()[:32]


def _account(user, token="", *, timeout=None) -> PlexAccount:
    return _client(client_id_for(user), token, timeout=timeout)


def _client(client_id, token="", *, timeout=None) -> PlexAccount:
    return PlexAccount(client_id, token, device=settings.DOMAIN_NAME, timeout=timeout)


def opened_in_browser(data) -> tuple[str, str] | None:
    """Return the PIN the member's browser opened at plex.tv, if its shape is one.

    Only the shape is trusted: plex.tv answers a PIN to the client that opened it alone.
    """
    pin_id = str(data.get("plex_pin") or "")
    code = str(data.get("plex_code") or "")
    if _PIN_ID.fullmatch(pin_id) and _PIN_CODE.fullmatch(code):
        return pin_id, code
    return None


def still_held(sign_in) -> bool:
    """Whether a sign-in nothing reads still holds a PIN or a token to end."""
    return sign_in is not None and not sign_in.is_reading and bool(sign_in.pin_id or sign_in.token)


def open_sign_in(user, *, forward_url: str, opened: tuple[str, str] | None = None) -> str:
    """Open a PIN at plex.tv, or keep the browser's, and return where it is approved."""
    held = plex_sign_in(user)
    if still_held(held):
        # Replaced, the last one would never be read again: its token is ended first.
        end(held)
    pin_id, code = opened or _account(user, timeout=HANDSHAKE_TIMEOUT).open_pin()
    PlexSignIn.objects.update_or_create(
        user=user,
        defaults={
            "pin_id": pin_id,
            "token": "",
            "opened_at": timezone.now(),
            "servers": [],
            "listed": False,
            "chosen": [],
            "watchlist": True,
            "account": True,
            "started_at": None,
            "error": "",
        },
    )
    return auth_url(client_id_for(user), code, forward_url=forward_url)


def list_servers(sign_in) -> list[dict] | None:
    """Return the servers the member can read, or ``None`` while Plex waits for them."""
    token = _account(sign_in.user, timeout=HANDSHAKE_TIMEOUT).pin_token(sign_in.pin_id)
    if not token:
        return None
    # Kept before anything else can fail: Plex will not hand it over again.
    sign_in.token = token
    sign_in.save(update_fields=["token", "updated_at"])
    servers = [
        {"id": server["id"], "name": server["name"], "owned": server["owned"]}
        for server in _account(sign_in.user, token, timeout=HANDSHAKE_TIMEOUT).servers()
    ]
    sign_in.servers = servers
    sign_in.listed = True
    sign_in.save(update_fields=["servers", "listed", "updated_at"])
    return servers


def arm(sign_in, *, chosen, watchlist: bool, account: bool = False) -> bool:
    """Say what the worker is to read, among the servers listed, and that it is on its way.

    False if nothing is.
    """
    listed = {server["id"] for server in sign_in.servers}
    picked = [server_id for server_id in dict.fromkeys(chosen) if server_id in listed]
    if not picked and not watchlist and not account:
        return False
    sign_in.chosen = picked
    sign_in.watchlist = watchlist
    sign_in.account = account
    sign_in.started_at = timezone.now()
    sign_in.error = ""
    sign_in.save(
        update_fields=["chosen", "watchlist", "account", "started_at", "error", "updated_at"]
    )
    return True


def approved(sign_in) -> bool:
    """Whether the member approved the PIN by now, its token then kept on the row.

    Plex hands the token over once; :class:`SignInLapsed` once it forgot the PIN.
    """
    if sign_in.token or not sign_in.pin_id:
        return True
    token = _account(sign_in.user, timeout=HANDSHAKE_TIMEOUT).pin_token(sign_in.pin_id)
    if not token:
        return False
    PlexSignIn.objects.filter(pk=sign_in.pk, pin_id=sign_in.pin_id).update(token=token)
    sign_in.token = token
    return True


def end(sign_in, *, error: str = "") -> None:
    """End a sign-in nothing is going to read with: Plex mints the token on approval."""
    try:
        pin_id, token = _spend(sign_in)
    except NothingArmed:
        return
    try:
        sign_out(client_id_for(sign_in.user), pin_id, token)
    finally:
        finish(sign_in, error=error)


def sign_out(client_id: str, pin_id: str, token: str) -> None:
    """Sign out the token a PIN gave, or will give once read, for the client that opened it."""
    try:
        if not token and pin_id:
            # Approved and never read: the first read is the one that has it.
            token = _client(client_id, timeout=HANDSHAKE_TIMEOUT).pin_token(pin_id)
        if token:
            _client(client_id, token, timeout=HANDSHAKE_TIMEOUT).sign_out()
    except UnreachableServer as failure:
        logger.warning("A Plex sign-in could not be ended: %s", type(failure).__name__)


def finish(sign_in, *, error: str = "") -> None:
    """Take everything off the row however the reading went, keeping only why it stopped.

    Only this sign-in's row: one the member opened since is left alone.
    """
    PlexSignIn.objects.filter(pk=sign_in.pk, opened_at=sign_in.opened_at).update(
        pin_id="",
        token="",
        opened_at=None,
        servers=[],
        listed=False,
        chosen=[],
        started_at=None,
        error=error,
        updated_at=timezone.now(),
    )


def _spend(sign_in) -> tuple[str, str]:
    """Take the PIN and the token off the row, so that only one run ever uses them."""
    taken = (
        PlexSignIn.objects.filter(pk=sign_in.pk)
        .exclude(pin_id="", token="")
        .update(pin_id="", token="", updated_at=timezone.now())
    )
    if not taken:
        raise NothingArmed
    return sign_in.pin_id, sign_in.token


def claim(sign_in) -> str:
    """Take the PIN off the row, so that one run alone reads; the token stays until it is ended.

    Left on the row, a token whose worker dies is still there for the reading's deadline to end.
    """
    claimed = (
        PlexSignIn.objects.filter(pk=sign_in.pk)
        .exclude(pin_id="")
        .update(pin_id="", updated_at=timezone.now())
    )
    if not claimed:
        raise NothingArmed
    return sign_in.token


def pull(sign_in, token: str) -> tuple[ImportJob, list[tuple[str, UnreachableServer, bool]]]:
    """Read what the member chose with the token :func:`claim` gave, and file it as an import.

    Says what could not be read; nothing read at all is raised, with the first reason.
    """
    user = sign_in.user
    if not token:
        raise UnreachableServer(Refusal.SIGN_IN_OVER)
    account = _account(user, token)
    missed: list[tuple[str, UnreachableServer, bool]] = []
    read: list[dict] = []
    watchlist = None
    budget = Budget(time.monotonic() + READ_SECONDS, ITEM_CAP)
    try:
        _nothing_waiting(user)
        servers = {server["id"]: server for server in account.servers()}
        for server_id in sign_in.chosen:
            named = _name_of(sign_in, server_id)
            server = servers.get(server_id)
            if server is None:
                missed.append((named, UnreachableServer(Refusal.SERVER_GONE), False))
                continue
            try:
                library = read_server(server, client_id_for(user), history=True, budget=budget)
            except UnreachableServer as error:
                missed.append((named, error, False))
                continue
            cut = library.pop("cut_short", None)
            if cut:
                missed.append((named, cut, True))
            read.append({"id": server["id"], "name": server["name"], **library})
        if sign_in.watchlist:
            try:
                watchlist = account.watchlist()
            except UnreachableServer as error:
                missed.append((WATCHLIST, error, False))
            if account.cut_short:
                missed.append((WATCHLIST, UnreachableServer(Refusal.LIBRARY_TOO_LARGE), True))
                account.cut_short = False
        activity = _activity(account, sign_in, missed)
        catalogue = _catalogue(account, watchlist, activity, missed)
    finally:
        account.sign_out()
    if not read and watchlist is None and activity is None:
        raise NothingRead(missed)
    payload = json.dumps(
        {"servers": read, "watchlist": watchlist, "account": activity, "catalogue": catalogue}
    ).encode("utf-8")
    with transaction.atomic():
        job = start(user, "plex", BytesIO(payload), filename="Plex")
        # Titles looked for by name only are all there.
        if any(name != CATALOGUE for name, _refusal, _partly in missed):
            job.partial = True
            job.save(update_fields=["partial", "updated_at"])
    return job, missed


def _activity(account, sign_in, missed) -> dict | None:
    """Read what the member marked on plex.tv itself, or say why it could not be."""
    if not sign_in.account:
        return None
    try:
        activity = {
            "history": account.history(),
            "ratings": account.ratings(),
            "reviews": account.reviews(),
        }
    except UnreachableServer as error:
        missed.append((ACCOUNT, error, False))
        return None
    if account.cut_short:
        missed.append((ACCOUNT, UnreachableServer(Refusal.HISTORY_TOO_LARGE), True))
    return activity


def _catalogue(account, watchlist, activity, missed) -> dict:
    """Ask Plex's catalogue for the numbers of every title the account named; else, by name."""
    wanted = [_key(item.get("ratingKey")) for item in watchlist or []]
    for listed in (activity or {}).values():
        for row in listed:
            item = row.get("item") or {}
            wanted += [item.get("id"), (item.get("parent") or {}).get("id")]
            wanted.append((item.get("grandparent") or {}).get("id"))
    if not any(wanted):
        return {}
    found, error = account.catalogue([plex_id for plex_id in wanted if plex_id])
    if error is not None:
        missed.append((CATALOGUE, error, True))
    return found


def _key(value) -> str:
    return value if isinstance(value, str) else ""


def _nothing_waiting(user) -> None:
    """Refuse to file a second import beside one the member has not finished."""
    if unfinished_job(user) is not None:
        raise UnreadableExport(
            _("Finish or discard the import you already have before starting another.")
        )


def _name_of(sign_in, server_id) -> str:
    return next(
        (server["name"] for server in sign_in.servers if server["id"] == server_id), server_id
    )


def road_state(user) -> dict:
    """What the Plex way in on the member's page draws: the sign-in they opened, if any."""
    return {"sign_in": plex_sign_in(user), "client": client_id_for(user)}
