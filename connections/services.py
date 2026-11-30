"""A member's connection to their own media server, and the one time this server dials it.

A backfill goes through the import pipeline and is never announced; live events are.
"""

from __future__ import annotations

import hashlib
import json
from io import BytesIO

from django.conf import settings
from django.utils import timezone

from connectors.jellyfin_connector import CONNECT_TIMEOUT, JellyfinConnector
from connectors.media_server import Refusal, UnreachableServer
from imports.models import ImportJob
from imports.services import start

from .browse import safe_browse_url
from .models import BIND_DEADLINE, JELLYFIN, MediaServerConnection, new_bind_code, new_secret

# Quick Connect calls run in the member's request, so they get the shortest read this project uses.
HANDSHAKE_TIMEOUT = (CONNECT_TIMEOUT, 5)


def connect(user, *, service=JELLYFIN, label="") -> MediaServerConnection:
    """Return this member's connection to ``service``, opening one if they have none.

    Never replaces an existing one: the secret is in their plugin's configuration.
    """
    return MediaServerConnection.objects.get_or_create(
        user=user, service=service, defaults={"label": label[:60]}
    )[0]


def regenerate(connection) -> MediaServerConnection:
    """Give the connection a new secret, and let the old address answer nobody.

    Events stop until the member points their server at the new address.
    """
    connection.secret = new_secret()
    connection.save(update_fields=["secret", "updated_at"])
    return connection


class NothingArmed(Exception):
    """Raised when the credentials were already taken: another run holds them, so this one stops
    silently.
    """


def arm_backfill(connection, *, base_url, token, remote_user_id="") -> None:
    """Put what a backfill needs on the member's own row, ready for a worker.

    The key cannot be a task argument (it would reach the broker): the credential waits here.
    """
    connection.pull_url = base_url
    connection.pull_token = token
    connection.pull_user_id = remote_user_id
    connection.pull_started_at = timezone.now()
    connection.pull_error = ""
    # A typed key settles the road: drop a leftover code, which :func:`_credentials_for` would read
    # first.
    connection.pull_code = ""
    connection.pull_secret = ""
    connection.pull_code_at = None
    connection.save(
        update_fields=[
            "pull_url",
            "pull_token",
            "pull_user_id",
            "pull_started_at",
            "pull_code",
            "pull_secret",
            "pull_code_at",
            "pull_error",
            "updated_at",
        ]
    )


def spend_credentials(connection) -> tuple[str, str, str]:
    """Take the armed credentials, wiping the key from the row in the same breath.

    A conditional write: exactly one of two concurrent workers gets the key.
    """
    taken = (
        MediaServerConnection.objects.filter(pk=connection.pk)
        .exclude(pull_token="")
        .update(pull_token="", updated_at=timezone.now())
    )
    if not taken:
        raise NothingArmed
    credentials = (connection.pull_url, connection.pull_token, connection.pull_user_id)
    connection.pull_token = ""
    return credentials


def finish_backfill(connection, *, error="") -> None:
    """Take the armed state off the row, whichever way the fetch went.

    Via the queryset: ``save`` raises on a row deleted mid-fetch, from inside a ``finally``.
    """
    connection.pull_url = ""
    connection.pull_token = ""
    connection.pull_user_id = ""
    connection.pull_started_at = None
    connection.pull_code = ""
    connection.pull_secret = ""
    connection.pull_code_at = None
    connection.pull_error = error
    MediaServerConnection.objects.filter(pk=connection.pk).update(
        pull_url="",
        pull_token="",
        pull_user_id="",
        pull_started_at=None,
        # A finished fetch leaves no code to keep.
        pull_code="",
        pull_secret="",
        pull_code_at=None,
        pull_error=error,
        updated_at=timezone.now(),
    )


# A key a member never types: Quick Connect, for members who cannot make an API key. Two of its
# calls run in the member's request: one small request each, shortest read.

# What :func:`pairing_state` found when it asked the member's server.
PAIRING_WAITING = "waiting"
PAIRING_LAPSED = "lapsed"
PAIRING_READY = "ready"


def device_name() -> str:
    """What the member reads where they approve the request: this site's domain, to tell servers
    apart.
    """
    return settings.DOMAIN_NAME


def device_id_for(connection) -> str:
    """A stable name for this connection among the devices a member can revoke.

    Stable so pairing twice replaces one device entry; hashed so their server learns no row id.
    """
    return hashlib.sha256(f"moviebuff-connection-{connection.pk}".encode()).hexdigest()[:32]


def _handshake(connection, base_url) -> JellyfinConnector:
    """A connector for the Quick Connect exchange: no token, and little patience."""
    return JellyfinConnector(
        base_url,
        device=device_name(),
        device_id=device_id_for(connection),
        timeout=HANDSHAKE_TIMEOUT,
    )


def open_pairing(connection, *, base_url) -> str:
    """Ask the member's server for a code, and keep what will be traded for it.

    Stored as the connector made it, so the fetch dials the string that was judged.
    """
    connector = _handshake(connection, base_url)
    opened = connector.open_quick_connect()
    connection.pull_url = connector.base_url
    connection.pull_code = str(opened.get("Code") or "")[:16]
    connection.pull_secret = str(opened.get("Secret") or "")[:128]
    connection.pull_code_at = timezone.now()
    connection.pull_error = ""
    connection.save(
        update_fields=[
            "pull_url",
            "pull_code",
            "pull_secret",
            "pull_code_at",
            "pull_error",
            "updated_at",
        ]
    )
    return connection.pull_code


def pairing_state(connection) -> str:
    """Ask the member's server whether they have approved the code yet.

    Asked before anything is spent: the trade is one-shot and cannot tell "not yet" from "expired".
    """
    if not connection.pull_secret or not connection.is_pairing:
        return PAIRING_LAPSED
    state = _handshake(connection, connection.pull_url).quick_connect_state(connection.pull_secret)
    if state is None:
        # Their server forgets the request after ten minutes, even when our clock disagrees.
        return PAIRING_LAPSED
    return PAIRING_READY if state.get("Authenticated") else PAIRING_WAITING


def cancel_pairing(connection) -> None:
    """Forget a code, so a member who fumbled can start again without waiting.

    The address goes too: the next attempt may be a correction.
    """
    connection.pull_url = ""
    connection.pull_code = ""
    connection.pull_secret = ""
    connection.pull_code_at = None
    connection.save(
        update_fields=["pull_url", "pull_code", "pull_secret", "pull_code_at", "updated_at"]
    )


def spend_pairing(connection) -> tuple[str, str]:
    """Take the armed secret, wiping it from the row in the same breath.

    Conditional like :func:`spend_credentials`: the server refuses the second trade of a secret.
    """
    taken = (
        MediaServerConnection.objects.filter(pk=connection.pk)
        .exclude(pull_secret="")
        .update(pull_secret="", updated_at=timezone.now())
    )
    if not taken:
        raise NothingArmed
    armed = (connection.pull_url, connection.pull_secret)
    connection.pull_secret = ""
    return armed


def open_binding(connection) -> str:
    """Mint the code a member carries to their own media server, and return it.

    Retried on collision (unique among live codes); an empty string after three collisions.
    """
    for _attempt in range(3):
        code = new_bind_code()
        taken = MediaServerConnection.objects.filter(bind_code=code).exists()
        if taken:
            continue
        MediaServerConnection.objects.filter(pk=connection.pk).update(
            bind_code=code, bind_code_at=timezone.now(), updated_at=timezone.now()
        )
        connection.bind_code = code
        connection.bind_code_at = timezone.now()
        return code
    return ""


def drop_binding(connection) -> None:
    """Forget a code the member will not type."""
    MediaServerConnection.objects.filter(pk=connection.pk).update(
        bind_code="", bind_code_at=None, updated_at=timezone.now()
    )
    connection.bind_code = ""
    connection.bind_code_at = None


def spend_binding(code, *, remote_user_id="", remote_user_name="", browse_url=""):
    """Trade a code for the connection it belongs to, once and never twice.

    A conditional update burns it; the browse address is judged first (the caller has a code).
    """
    code = (code or "").strip().upper()
    if not code:
        return None
    fresh = timezone.now() - BIND_DEADLINE
    connection = MediaServerConnection.objects.filter(
        bind_code=code, bind_code_at__gte=fresh
    ).first()
    if connection is None:
        return None
    # Written only when present: an older plugin sends none and must not blank a hand-corrected
    # address.
    address = safe_browse_url(browse_url)
    burned = MediaServerConnection.objects.filter(pk=connection.pk, bind_code=code).update(
        bind_code="",
        bind_code_at=None,
        remote_user_id=str(remote_user_id or "")[:64],
        remote_user_name=str(remote_user_name or "")[:120],
        **({"browse_url": address} if address else {}),
        updated_at=timezone.now(),
    )
    if not burned:
        return None
    connection.refresh_from_db()
    return connection


def arm_fetch(connection) -> None:
    """Say a fetch is on its way, on the road that has no key to arm.

    The secret stays for the worker to claim; the approved code is dropped.
    """
    connection.pull_started_at = timezone.now()
    connection.pull_code = ""
    connection.pull_code_at = None
    connection.pull_error = ""
    connection.save(
        update_fields=["pull_started_at", "pull_code", "pull_code_at", "pull_error", "updated_at"]
    )


def _credentials_for(connection) -> tuple[str, str, str, bool]:
    """What will open this member's library, and whether it is ours to hand back.

    A Quick Connect token is a session this server opened and must close; it is never stored.
    """
    if connection.pull_secret:
        base_url, secret = spend_pairing(connection)
        token, remote_user_id = _handshake(connection, base_url).claim_quick_connect(secret)
        return base_url, token, remote_user_id, True
    base_url, token, remote_user_id = spend_credentials(connection)
    return base_url, token, remote_user_id, False


def pull(connection) -> ImportJob:
    """Read a member's whole library once, and file it as an import to review.

    The only call out; errors reach :func:`connections.tasks.pull_library`, which writes the reason.
    """
    if connection.service != JELLYFIN:
        # Jellyfin only (``Id``, ``UserData``, ``Items``): another kind needs its own connector,
        # gated by :data:`connections.forms.PULL_FORMS`.
        raise UnreachableServer(Refusal.UNSUPPORTED_KIND)
    base_url, token, remote_user_id, borrowed = _credentials_for(connection)
    connector = JellyfinConnector(
        base_url, token, device=device_name(), device_id=device_id_for(connection)
    )
    try:
        if not remote_user_id:
            # The token implies whose library this is.
            remote_user_id = str((connector.whoami() or {}).get("Id") or "")
        if not remote_user_id:
            raise UnreachableServer(Refusal.NO_ACCOUNT)
        library = connector.library(remote_user_id)
    finally:
        if borrowed:
            # A session this server opened is this server's to close, however the fetch went.
            connector.sign_out()
    # A favourite is invisible to the live half: this is where the switch means anything.
    if not connection.record_favourites:
        _drop_favourites(library)
    # Wrapped as the server answers: the reader also reads a file a member saved from their browser.
    payload = json.dumps({"Items": library}).encode("utf-8")
    return start(connection.user, JELLYFIN, BytesIO(payload), filename="jellyfin-library.json")


def _drop_favourites(library) -> None:
    """Take the stars off a library before it is read, leaving everything else.

    What a star means is settled in :mod:`imports.sources.jellyfin`.
    """
    for item in library:
        data = item.get("UserData")
        if isinstance(data, dict):
            data.pop("IsFavorite", None)
