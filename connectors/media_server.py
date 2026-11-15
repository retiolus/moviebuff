"""Dialling a server a member names: the address guard and the bounded read.

Shared by every client that reads a member's own media server, because the
danger is the address, not the software behind it. Jellyfin and Plex answer
different questions; what both of them are is a host somebody outside this
server chose, and that is what this module is about.

Every other client in this directory dials one service, at one address this
project picked and vetted years ago. The clients built on this one dial whatever
a member typed into a form, or whatever their account says their server answers
at, which makes them the only outbound calls on this server whose target is
chosen by somebody outside it. That matters because MovieBuff runs on a public
VPS, where the addresses worth reaching are not out on the internet at all: they
are the machine itself, the container network beside it, and the cloud provider's
metadata service one hop away. A url arriving here is therefore not a string, it
is a claim, and :func:`checked_base_url` is where the claim is settled before the
connector will carry it anywhere: it hands back the address as every request will
be glued to it, and the addresses those requests will be dialled at.

Settling it means refusing anything that is not ``https`` — the member's own
access token travels with every request — and then resolving the name and
looking at *every* address it answers with, not the first: one record pointing
inside is enough to make the request worth sending for somebody who is not the
member. A host that is already a bare address is judged on the spot, without a
lookup, because there is nothing to resolve. Turning an address away costs a
member nothing — the VPS cannot route to its living-room subnet in any case, so
no import that could have worked is lost — which is why the guard is allowed to
be blunt. Redirects are refused on the same grounds: a ``302`` names a second
address that the check never saw, and following one would hand back everything
the check was for.

The lookup itself is given a deadline, and it is the one bound that has nothing
to do with sockets. The address is judged while a member is still looking at the
form it was typed into, and a name is resolved by a library call that answers to
its own budget of tens of seconds and to nothing said from here — so somebody who
owns a name can point it at a nameserver that never replies and hold a worker per
press. What bounds that is :data:`RESOLVE_SECONDS`: the lookup cannot be
cancelled, but waiting for it can be given up on.

The name is asked once, and once is the point. Resolving to judge it and then
letting :mod:`requests` resolve it again on the way out would leave the check
holding one address and the socket another, which is the whole of DNS rebinding:
a name is only public at the moment somebody looks. So the addresses that were
judged are carried onto the connection itself through
:mod:`moviebuff.dialling`, and every request made here goes to one of them, in
the order the resolver gave them. The name stays on the request for everything
else — the ``Host`` header a reverse proxy routes on, the SNI, and the name the
certificate is matched against — so the two guards that already stood behind this
still do: ``https`` is required, so nothing that speaks plain, the metadata
service included, is reachable at all, and certificates are verified, so an
internal listener answering in the member's place presents a name that is not the
one asked for.

What leaves here on failure is an :class:`UnreachableServer` carrying a
:class:`Refusal` — the address is wrong, the key was refused, the server said
nothing — and never a sentence. Wording it is the caller's business, in the
member's language: nothing under ``connectors/`` imports Django, and a client
that reached for :func:`gettext` would drag the whole framework into a package
that is meant to be readable on its own.

The read is bounded the way every other outbound call in this project is — a
connect and read timeout, a capped body, no redirect chain — and given a
deadline of its own, since a read timeout only says how long a single byte may
take to arrive and a server dribbling one byte every nine seconds never trips it.
Bodies are read exactly as they came off the wire, uncompressed: asking for a
compressed answer and capping what is decoded caps nothing at all, a few
megabytes of zeroes being several gigabytes once expanded.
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

# Read in pieces so that the cap and the deadline are both asked about while the
# body is still arriving, rather than after it has all been taken in.
READ_CHUNK = 64 * 1024

# How long a name may be looked up for. The address a member typed is judged
# before their form is accepted, so this lookup happens with somebody sitting in
# front of the field it belongs to — and a lookup is the one bound the timeouts
# above do not cover, since the stub resolver answers to its own budget of tens
# of seconds and to nothing said from here. A member who owns a name can point it
# at a nameserver that never answers, and a handful of presses would then hold
# every worker this site has. Five seconds is past what a cold cache needs and
# well short of what a resolver left to itself would spend.
RESOLVE_SECONDS = 5


class Refusal(StrEnum):
    """Why a member's media server could not be used, one per thing they could do about it.

    Each is a different remedy rather than a different fault: two failures a
    member answers the same way are one reason, and one failure with two answers
    is two.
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


class UnreachableServer(Exception):
    """A member's media server could not be used, and why.

    ``host`` is the name the address gave, for the reasons that are about it, and
    ``status`` the code a server answered with, for the one that is about that.
    """

    def __init__(self, reason: Refusal, *, host: str = "", status: int | None = None):
        super().__init__(f"{reason} {host}".strip() if host else str(reason))
        self.reason = reason
        self.host = host
        self.status = status


class ServerRefused(UnreachableServer):
    """The server answered, and what it answered was a refusal.

    A subclass rather than a second exception, so that everything already
    catching :class:`UnreachableServer` — which is every caller that only wants
    to tell a member their fetch stopped — keeps catching this unchanged. What it
    adds is the status, for the two or three places where the difference between
    one refusal and another is the whole of the answer: a Quick Connect request
    turned away with ``401`` means the feature is switched off on that server,
    and a code looked up with ``404`` means it lapsed while nobody was typing.
    """

    def __init__(self, status: int):
        super().__init__(_answered_badly(status), status=status)


_Address = ipaddress.IPv4Address | ipaddress.IPv6Address


def _is_public(address: _Address) -> bool:
    """Whether an address is one the open internet could have answered from.

    The named ranges are the ones a member's own network actually lives in — the
    loopback the site itself listens on, the ``169.254`` the metadata service
    hides behind, the RFC 1918 blocks a homelab uses. ``is_global`` is asked as
    well because it catches what those names miss, carrier-grade NAT at
    ``100.64/10`` being the one that matters: Python does not call it private,
    and it is still somebody's inside. Multicast and reserved are asked
    separately because ``224.0.0.0/4`` reports itself as global.
    """
    if address.is_multicast or address.is_reserved:
        return False
    if address.is_loopback or address.is_link_local or address.is_private:
        return False
    if address.is_unspecified:
        return False
    return address.is_global


def _lookup(host: str, port: int) -> tuple[list | None, Exception | None]:
    """Look a name up, and stop waiting on a resolver that has decided not to answer.

    Done on a thread of its own because ``socket.getaddrinfo`` takes no deadline
    and honours none: it is the C library's call, and the only thing that ends it
    early is the resolver's own budget. What a thread buys is not a way to cancel
    the lookup but a way to stop waiting for it — the thread is left to finish
    into a dictionary nobody will read, and the caller answers whoever is waiting.
    Both outcomes come back rather than being raised here, so that a name nobody
    could resolve and a name nobody answered about stay two different sentences.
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

    A name that resolves to nothing readable is refused rather than allowed
    through unjudged, since an address this cannot make sense of is one the guard
    below cannot make sense of either.

    A lookup that never came back is its own refusal, and deliberately not the
    same one. "Check it for a typo" is the wrong thing to tell somebody whose
    address is spelled perfectly and whose nameserver is asleep, and trying again
    is the only thing that answers it.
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

    A bare address is judged as written, with no lookup to do. A name is judged
    on all of its records rather than the one that happens to be tried first,
    since a name answering with a public address and a private one is a name
    whose private answer can be served to us on the request that counts.

    They come back rather than being thrown away because judging a name and then
    dialling it are two questions, and the resolver is free to answer them
    differently. What is dialled is what was judged — see :mod:`moviebuff.dialling`.
    """
    written = _written_address(host)
    addresses = [written] if written is not None else _resolved_addresses(host, port)
    for address in addresses:
        if not _is_public(address):
            raise UnreachableServer(Refusal.PRIVATE_ADDRESS, host=host)
    return [str(address) for address in addresses]


def safe_base_url(url: str) -> str:
    """Return the address a member gave, normalised, or refuse to carry it.

    For a form, which has a field to put the refusal next to and nothing to dial.
    """
    return checked_base_url(url)[0]


def checked_base_url(url: str) -> tuple[str, list[str]]:
    """Return the address a member gave, normalised, and where it may be dialled.

    What comes back is the scheme, the host and the port as written, keeping any
    path — Jellyfin behind a reverse proxy commonly lives under ``/jellyfin`` —
    and dropping the trailing slash, the query and the fragment. Dropping them is
    not tidiness: this string is glued to a path for every request the connector
    makes, and a base url carrying a query of its own would corrupt each one.
    """
    try:
        parsed = urlparse((url or "").strip())
        host = parsed.hostname
        port = parsed.port
    except ValueError as error:
        raise UnreachableServer(Refusal.NOT_AN_ADDRESS) from error
    if parsed.scheme != "https":
        # Plain http is refused rather than carried. The address has already been
        # made to be a public one — a private answer is turned away above — so
        # what is on the far side of this is the open internet, and the request
        # carries the member's own access token in a header. There is no version
        # of that worth sending in the clear, and a member whose server has no
        # certificate can still save its answer out of a browser and upload it.
        raise UnreachableServer(Refusal.NOT_HTTPS)
    if not host:
        raise UnreachableServer(Refusal.NO_HOST)
    addresses = _reachable_addresses(host, port or (443 if parsed.scheme == "https" else 80))
    # A resolved IPv6 host comes back from urlparse without its brackets, and the
    # colons in it would be read as a port if they went back in bare.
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
    """Fetch one JSON document from a checked address, bounded, or say why not.

    Shaped after :mod:`connectors._http`, which answers every failure with
    ``None``. That is right for a rating badge that can simply not appear, and
    wrong here: a member who mistyped one of two fields has to be told which, so
    each way of failing raises its own :class:`Refusal`. What to do about one is
    said where it is worded, since the remedy depends on the software read — a
    Jellyfin library can be saved out of a browser, a Plex one cannot.

    The answer is asked for uncompressed and read as it came. A compressed one
    would have to be expanded before it could be measured, and expanding is
    where the cap stops meaning anything. A server that compresses anyway is
    answering something this cannot read, and says so like any other answer that
    is not JSON.
    """
    left = deadline - time.monotonic()
    if left <= 0:
        raise UnreachableServer(Refusal.TOO_SLOW)
    try:
        # Bounded as a whole as well as read by read: a timeout only says how
        # long one read off the socket may take, and a server sending a byte just
        # before each one runs out would hold a worker for as long as it liked.
        with dialling.request(
            method,
            url,
            addresses=addresses,
            within=left,
            headers={**headers, "Accept": "application/json", "Accept-Encoding": "identity"},
            json=body,
            timeout=timeout,
            stream=True,
            allow_redirects=False,
        ) as response:
            if response.status_code != 200:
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
    """Read an answer a piece at a time, and stop at whichever bound comes first.

    Both bounds have to be asked about while the body is still arriving. A size
    asked about afterwards is a size already held, and a clock asked about
    afterwards has already been run out: a server sending a byte at a time, just
    often enough that no single read times out, would otherwise hold this open
    for as long as it liked.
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
