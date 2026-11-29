"""Dial a server a member names: the address guard and the bounded read all clients share.

The address is chosen by someone outside; the VPS can reach itself and the cloud metadata service.
"""

from __future__ import annotations

import ipaddress
import json
import socket
import threading
import time
from enum import StrEnum
from urllib.parse import urlparse

import requests

from moviebuff import dialling

# Read in pieces so the cap and the deadline are checked while the body arrives.
READ_CHUNK = 64 * 1024

# plex.tv answers 201 Created for a sign-in it opened.
ANSWERED = (200, 201)

# Name lookup deadline: the resolver's own budget is tens of seconds, and a nameserver that never
# answers would hold a worker.
RESOLVE_SECONDS = 5


class Refusal(StrEnum):
    """Why a member's media server could not be used, one per remedy: two failures answered the
    same way are one reason.
    """

    NOT_AN_ADDRESS = "not_an_address"
    NOT_HTTPS = "not_https"
    NO_HOST = "no_host"
    UNKNOWN_NAME = "unknown_name"
    LOOKUP_TOO_SLOW = "lookup_too_slow"
    PRIVATE_ADDRESS = "private_address"
    NO_ANSWER = "no_answer"
    KEY_REFUSED = "key_refused"
    REDIRECTED = "redirected"
    NOT_FOUND = "not_found"
    ERROR_STATUS = "error_status"
    TOO_LARGE = "too_large"
    TOO_SLOW = "too_slow"
    UNREADABLE = "unreadable"
    NOT_JELLYFIN = "not_jellyfin"
    QUICK_CONNECT_OFF = "quick_connect_off"
    TOO_OLD = "too_old"
    CODE_NOT_HONOURED = "code_not_honoured"
    NO_ACCOUNT = "no_account"
    UNSUPPORTED_KIND = "unsupported_kind"
    PLEX_AWAY = "plex_away"
    PLEX_REFUSED = "plex_refused"
    PLEX_UNREADABLE = "plex_unreadable"
    SIGN_IN_OVER = "sign_in_over"
    NO_REMOTE_ACCESS = "no_remote_access"
    NOT_SHARED = "not_shared"
    SERVER_GONE = "server_gone"
    LIBRARY_TOO_LARGE = "library_too_large"
    HISTORY_TOO_LARGE = "history_too_large"
    NOTHING_CHOSEN = "nothing_chosen"
    NO_PLEX_PASS = "no_plex_pass"


class UnreachableServer(Exception):
    """A member's media server could not be used, and why; ``host`` and ``status`` serve the
    reasons about them.
    """

    def __init__(self, reason: Refusal, *, host: str = "", status: int | None = None):
        super().__init__(f"{reason} {host}".strip() if host else str(reason))
        self.reason = reason
        self.host = host
        self.status = status


class ServerRefused(UnreachableServer):
    """The server answered with a refusal; ``status`` tells Quick Connect ``401`` (off) from
    ``404`` (lapsed), and ``reason`` replaces it when plex.tv refused rather than the server.
    """

    def __init__(self, status: int, reason: Refusal | None = None):
        super().__init__(reason or _answered_badly(status), status=status)


_Address = ipaddress.IPv4Address | ipaddress.IPv6Address


def _is_public(address: _Address) -> bool:
    """Whether an address is one the open internet could have answered from.

    ``is_global`` catches CGNAT (``100.64/10``); multicast is asked apart as ``224/4`` reads global.
    """
    if address.is_multicast or address.is_reserved:
        return False
    if address.is_loopback or address.is_link_local or address.is_private:
        return False
    if address.is_unspecified:
        return False
    return address.is_global


def _lookup(host: str, port: int) -> tuple[list | None, Exception | None]:
    """Look a name up, giving up waiting on a resolver that never answers.

    ``getaddrinfo`` takes no deadline: the thread is left to finish and only the waiting stops.
    """
    outcome: dict = {}

    def resolve() -> None:
        try:
            outcome["infos"] = socket.getaddrinfo(host, port, proto=socket.IPPROTO_TCP)
        except Exception as error:
            outcome["error"] = error

    looking = threading.Thread(target=resolve, daemon=True)
    looking.start()
    looking.join(RESOLVE_SECONDS)
    return outcome.get("infos"), outcome.get("error")


def _resolved_addresses(host: str, port: int) -> list[_Address]:
    """Return every address ``host`` answers to, or refuse when it answers to none.

    A lookup that never came back is its own refusal: "check the typo" is wrong there.
    """
    infos, failure = _lookup(host, port)
    if failure is not None:
        raise UnreachableServer(Refusal.UNKNOWN_NAME, host=host) from failure
    if infos is None:
        raise UnreachableServer(Refusal.LOOKUP_TOO_SLOW, host=host)
    try:
        addresses = [ipaddress.ip_address(info[4][0]) for info in infos if info[4]]
    except (ValueError, IndexError) as error:
        raise UnreachableServer(Refusal.UNKNOWN_NAME, host=host) from error
    if not addresses:
        raise UnreachableServer(Refusal.UNKNOWN_NAME, host=host)
    return addresses


def _written_address(host: str) -> _Address | None:
    """Return the address a host is, when it is one rather than a name to look up."""
    try:
        return ipaddress.ip_address(host)
    except ValueError:
        return None


def _reachable_addresses(host: str, port: int) -> list[str]:
    """Return the addresses this host may be dialled at, or refuse the host.

    Judged on every record; those addresses are what gets dialled (:mod:`moviebuff.dialling`).
    """
    written = _written_address(host)
    addresses = [written] if written is not None else _resolved_addresses(host, port)
    for address in addresses:
        if not _is_public(address):
            raise UnreachableServer(Refusal.PRIVATE_ADDRESS, host=host)
    return [str(address) for address in addresses]


def safe_base_url(url: str) -> str:
    """Return the address a member gave, normalised, or refuse to carry it; for forms, which dial
    nothing.
    """
    return checked_base_url(url)[0]


def checked_base_url(url: str) -> tuple[str, list[str]]:
    """Return the normalised address a member gave and where it may be dialled.

    The path is kept (``/jellyfin``); query and fragment would corrupt every request glued to it.
    """
    try:
        parsed = urlparse((url or "").strip())
        host = parsed.hostname
        port = parsed.port
    except ValueError as error:
        raise UnreachableServer(Refusal.NOT_AN_ADDRESS) from error
    if parsed.scheme != "https":
        # Plain http is refused: the token travels in a header, and a member without a certificate
        # can upload a saved export instead.
        raise UnreachableServer(Refusal.NOT_HTTPS)
    if not host:
        raise UnreachableServer(Refusal.NO_HOST)
    addresses = _reachable_addresses(host, port or (443 if parsed.scheme == "https" else 80))
    # urlparse drops the brackets of an IPv6 host; bare colons would read as a port.
    netloc = f"[{host}]" if ":" in host else host
    if port:
        netloc = f"{netloc}:{port}"
    return f"{parsed.scheme}://{netloc}{parsed.path.rstrip('/')}", addresses


def _answered_badly(status: int) -> Refusal:
    """Say what a status code means to somebody who typed an address into a form."""
    if status in (401, 403):
        return Refusal.KEY_REFUSED
    if 300 <= status < 400:
        return Refusal.REDIRECTED
    if status == 404:
        return Refusal.NOT_FOUND
    return Refusal.ERROR_STATUS


def fetch_json(
    method: str,
    url: str,
    *,
    addresses: list[str],
    headers: dict[str, str],
    timeout,
    deadline: float,
    max_bytes: int,
    body: dict | None = None,
):
    """Fetch one JSON document from a checked address, bounded, or raise a :class:`Refusal`.

    Unlike :mod:`connectors._http` it raises: a member must be told which field was wrong.
    """
    left = deadline - time.monotonic()
    if left <= 0:
        raise UnreachableServer(Refusal.TOO_SLOW)
    try:
        # A whole-fetch deadline as well: a timeout bounds one read, not a server sending a byte
        # before each expires.
        with dialling.request(
            method,
            url,
            addresses=addresses,
            within=left,
            headers={**headers, "Accept": "application/json", "Accept-Encoding": "identity"},
            json=body,
            timeout=timeout,
            stream=True,
            # A redirect names an address the check never saw.
            allow_redirects=False,
        ) as response:
            if response.status_code not in ANSWERED:
                raise ServerRefused(response.status_code)
            length = response.headers.get("Content-Length")
            if length is not None and length.isdigit() and int(length) > max_bytes:
                raise UnreachableServer(Refusal.TOO_LARGE)
            read = _read_bounded(response, deadline, max_bytes)
    except requests.RequestException as error:
        raise UnreachableServer(Refusal.NO_ANSWER, host=urlparse(url).hostname or "") from error
    try:
        return json.loads(read)
    except ValueError as error:
        raise UnreachableServer(Refusal.UNREADABLE) from error


def _read_bounded(response, deadline: float, max_bytes: int) -> bytes:
    """Read an answer a piece at a time, stopping at whichever bound comes first: size or
    deadline.
    """
    read = []
    size = 0
    for chunk in response.raw.stream(READ_CHUNK, decode_content=False):
        read.append(chunk)
        size += len(chunk)
        if size > max_bytes:
            raise UnreachableServer(Refusal.TOO_LARGE)
        if time.monotonic() > deadline:
            raise UnreachableServer(Refusal.TOO_SLOW)
    return b"".join(read)
