"""Reading a member's own Jellyfin library, at an address only they can give.

Every other client in this directory dials one service, at one address this
project picked and vetted years ago. This one dials whatever a member typed into
a form, which makes it the only outbound call on this server whose target is
chosen by somebody outside it. That matters because MovieBuff runs on a public
VPS, where the addresses worth reaching are not out on the internet at all: they
are the machine itself, the container network beside it, and the cloud provider's
metadata service one hop away. A url arriving here is therefore not a string, it
is a claim, and :func:`safe_base_url` is where the claim is settled before the
connector will carry it anywhere.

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

What the guard does not settle is the name being answered twice. It resolves,
judges, and then :mod:`requests` resolves again when the request goes out, so a
name whose records change between the two is a name the check saw one address of
and the socket another. Two things stand behind it and are the reason this is a
narrow hole rather than the usual one: ``https`` is required, so nothing that
speaks plain — the metadata service among them — can be reached at all, and
certificates are verified, so an internal listener answering in place of the
member's server presents a name that is not the one asked for and the request
fails. What is left is how long the failure takes, which is a way of learning
which ports are open and nothing more, and the caller's own budget is what bounds
that. Closing it properly means pinning the address that was judged onto the
connection that is made, which is a transport of our own rather than a check.

What leaves here on failure is an :class:`UnreachableServer` carrying one plain
English sentence a member can act on — the address is wrong, the token was
refused, the server said nothing. Putting it in their language is the view's
business, not this module's: nothing under ``connectors/`` imports Django, and a
client that reached for :func:`gettext` would drag the whole framework into a
package that is meant to be readable on its own.

The fetch itself is bounded the way every other outbound call in this project is
— a connect and read timeout, a capped body, no redirect chain — with three
bounds of its own, because every one of those is a bound on a *socket* and none
of them is a bound on a stranger. A library arrives a page at a time and stops at
a fixed number of items, so nobody's hundred thousand episodes decide what an
import costs; the pages are counted as the far side sent them rather than as they
were kept, so a page of nothing readable still ends the run; and the whole of it
is given a deadline, since a read timeout only says how long a single byte may
take to arrive and a server dribbling one byte every nine seconds never trips it.
Bodies are read exactly as they came off the wire, uncompressed, for the same
family of reason: asking for a compressed answer and capping what is decoded caps
nothing at all, a few megabytes of zeroes being several gigabytes once expanded.
"""

from __future__ import annotations

import ipaddress
import json
import socket
import threading
import time
from urllib.parse import quote, urlencode, urlparse

import requests

# Jellyfin is usually a small machine at the end of a domestic uplink, so it is
# given rather more patience to answer than a commercial API would get.
CONNECT_TIMEOUT = 3.05
READ_TIMEOUT = 10
DEFAULT_TIMEOUT = (CONNECT_TIMEOUT, READ_TIMEOUT)

# A page of two hundred items runs to a few hundred kilobytes. Four megabytes is
# far past anything Jellyfin sends and far short of anything that would hurt: the
# cap exists so that the far side does not get to choose, not because we know the
# size.
MAX_PAGE_BYTES = 4 * 1024 * 1024

PAGE_SIZE = 200
ITEM_CAP = 10000

# How long the whole of one library fetch may take, however many pages that is.
# The timeouts above bound a single read and nothing else: a server answering one
# byte every nine seconds never trips either of them, and fifty pages of that is
# a worker held for an afternoon by whoever typed the address. A minute is well
# past what a home server on a slow uplink needs for ten thousand items, and a
# member whose library genuinely will not come across in one is not stuck — they
# can save it out of their browser and upload the file, which is the same road.
TOTAL_SECONDS = 60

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

# Films, series and episodes are the three things this project has shelves for;
# the fields are the ones matching needs and nothing else, because everything
# asked for here is paid for in bytes on somebody's home connection.
ITEM_TYPES = "Movie,Series,Episode"
ITEM_FIELDS = "ProviderIds,ParentIndexNumber,IndexNumber,ProductionYear"


class UnreachableServer(Exception):
    """A member's media server could not be used, and why, in one sentence."""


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
    unknown = f"No server could be found at the name {host}, so check the address for a typo."
    infos, failure = _lookup(host, port)
    if failure is not None:
        raise UnreachableServer(unknown) from failure
    if infos is None:
        raise UnreachableServer(
            f"Looking up the name {host} took too long, so try again in a moment."
        )
    try:
        addresses = [ipaddress.ip_address(info[4][0]) for info in infos if info[4]]
    except (ValueError, IndexError) as error:
        raise UnreachableServer(unknown) from error
    if not addresses:
        raise UnreachableServer(unknown)
    return addresses


def _written_address(host: str) -> _Address | None:
    """Return the address a host is, when it is one rather than a name to look up."""
    try:
        return ipaddress.ip_address(host)
    except ValueError:
        return None


def _refuse_unreachable(host: str, port: int) -> None:
    """Refuse a host that names this machine or the network around it.

    A bare address is judged as written, with no lookup to do. A name is judged
    on all of its records rather than the one that happens to be tried first,
    since a name answering with a public address and a private one is a name
    whose private answer can be served to us on the request that counts.
    """
    written = _written_address(host)
    addresses = [written] if written is not None else _resolved_addresses(host, port)
    for address in addresses:
        if not _is_public(address):
            raise UnreachableServer(
                f"The address {host} points at a private network that this server cannot reach, "
                "so a media server it can import from has to be one reachable from the internet."
            )


def safe_base_url(url: str) -> str:
    """Return the address a member gave, normalised, or refuse to carry it.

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
        raise UnreachableServer("That address could not be read as a web address.") from error
    if parsed.scheme != "https":
        # Plain http is refused rather than carried. The address has already been
        # made to be a public one — a private answer is turned away above — so
        # what is on the far side of this is the open internet, and the request
        # carries the member's own access token in a header. There is no version
        # of that worth sending in the clear, and a member whose server has no
        # certificate can still save its answer out of a browser and upload it.
        raise UnreachableServer(
            "A media server address has to start with https:// — the key you gave "
            "travels with the request, and nothing here will send one unencrypted."
        )
    if not host:
        raise UnreachableServer(
            "That address names no server, so give the host and port of your media server."
        )
    _refuse_unreachable(host, port or (443 if parsed.scheme == "https" else 80))
    # A resolved IPv6 host comes back from urlparse without its brackets, and the
    # colons in it would be read as a port if they went back in bare.
    netloc = f"[{host}]" if ":" in host else host
    if port:
        netloc = f"{netloc}:{port}"
    return f"{parsed.scheme}://{netloc}{parsed.path.rstrip('/')}"


def _too_much() -> str:
    """Say that an answer was too large, without naming a number to a member."""
    return (
        "Your media server sent more at once than can be read here, "
        "so import it in smaller libraries if you can."
    )


def _too_slow() -> str:
    """Say that an answer never finished arriving, and name the way round it."""
    return (
        "Your media server took too long to send its library, so save it from your "
        "own browser and upload the file instead."
    )


def _answered_badly(status: int) -> str:
    """Say what a status code means to somebody who typed an address into a form."""
    if status in (401, 403):
        return "Your media server refused that access token, so check it and make a new one."
    if 300 <= status < 400:
        return (
            "Your media server redirected the request, which is not followed here, "
            "so give the address it redirects to instead."
        )
    if status == 404:
        return (
            "Nothing at that address answered as a media server, "
            "so check the address, including any path it is served under."
        )
    return f"Your media server answered {status} rather than the library it was asked for."


class JellyfinConnector:
    """Fetch a member's library from their own Jellyfin server, once.

    Built for the backfill and nothing else. Live viewings arrive on their own as
    webhooks, so this makes no attempt to poll, to watch, or to hold anything
    between calls; the credentials it is given are used for the length of one
    import and are never written down.
    """

    def __init__(self, base_url: str, token: str, *, timeout=DEFAULT_TIMEOUT):
        self.base_url = safe_base_url(base_url)
        self.token = (token or "").strip()
        self.timeout = timeout

    def whoami(self) -> dict | None:
        """Return the account the token belongs to, if it describes one.

        A member need not know their own Jellyfin user id, and the token already
        implies it, so this is how the import learns whose library to read. It
        answers ``None`` only when the server replied with something that is not
        an account at all; every other way of failing is raised, because the
        member is sitting in front of a form waiting to be told which of the two
        things they typed was wrong.
        """
        data = self._get("/Users/Me")
        return data if isinstance(data, dict) else None

    def library(self, user_id: str, *, page: int = PAGE_SIZE, cap: int = ITEM_CAP) -> list[dict]:
        """Return every item in a member's library, as Jellyfin describes them.

        Paged, and stopping on the first page that comes back shorter than what
        was asked for, which is Jellyfin's way of saying there is no more. The
        cap is the real end of it: it bounds both the number of requests made to
        somebody's home server and the amount held here at once, and it is
        applied by asking for less rather than by fetching and discarding.

        What the cap counts is what the far side sent, not what was worth
        keeping, and the difference is the whole of why it is a bound at all. A
        server answering every page with two hundred things that are not library
        rows leaves nothing kept, and a cap counting kept rows would ask it again
        for ever.
        """
        page = max(1, min(page, cap))
        deadline = time.monotonic() + TOTAL_SECONDS
        items: list[dict] = []
        # Counted from what the server sent rather than from what was kept: an
        # entry dropped just below still took up a place in Jellyfin's numbering,
        # and asking from the wrong index would skip the item that followed it.
        start = 0
        while start < cap:
            wanted = min(page, cap - start)
            sent = self._page(user_id, start, wanted, deadline)
            start += len(sent)
            items.extend(entry for entry in sent if isinstance(entry, dict))
            if len(sent) < wanted:
                break
        return items

    def _page(self, user_id: str, start: int, limit: int, deadline: float) -> list:
        """Return one page as the server sent it, refusing anything that is not a library."""
        data = self._get(
            f"/Users/{quote(str(user_id), safe='')}/Items",
            {
                "Recursive": "true",
                "IncludeItemTypes": ITEM_TYPES,
                "Fields": ITEM_FIELDS,
                "enableUserData": "true",
                "StartIndex": start,
                "Limit": limit,
            },
            deadline=deadline,
        )
        found = data.get("Items") if isinstance(data, dict) else None
        if not isinstance(found, list):
            raise UnreachableServer(
                "Your media server answered something that is not a library, "
                "so check that the address points at Jellyfin."
            )
        return found

    def _get(self, path: str, params: dict | None = None, *, deadline: float | None = None):
        """Fetch one JSON document, bounded, and say plainly when it does not come.

        Shaped after :mod:`connectors._http`, which answers every failure with
        ``None``. That is right for a rating badge that can simply not appear,
        and wrong here: a member who mistyped one of two fields has to be told
        which, so each way of failing gets its own sentence instead.

        The answer is asked for uncompressed and read as it came. A compressed
        one would have to be expanded before it could be measured, and expanding
        is where the cap stops meaning anything: a few megabytes of one repeated
        byte are several gigabytes of memory by the time anything here could
        count them, and this address is one somebody outside chose. A server that
        compresses anyway is answering something this cannot read, and says so
        below like any other answer that is not a library.
        """
        url = f"{self.base_url}{path}"
        if params:
            url = f"{url}?{urlencode(params)}"
        headers = {
            "Accept": "application/json",
            "Accept-Encoding": "identity",
            "Authorization": f'MediaBrowser Token="{self.token}"',
        }
        if deadline is None:
            deadline = time.monotonic() + TOTAL_SECONDS
        try:
            with requests.get(
                url,
                headers=headers,
                timeout=self.timeout,
                stream=True,
                allow_redirects=False,
            ) as response:
                if response.status_code != 200:
                    raise UnreachableServer(_answered_badly(response.status_code))
                length = response.headers.get("Content-Length")
                if length is not None and length.isdigit() and int(length) > MAX_PAGE_BYTES:
                    raise UnreachableServer(_too_much())
                body = _read_bounded(response, deadline)
        except requests.RequestException as error:
            raise UnreachableServer(
                f"Nothing answered at {self.base_url}, so check that the server is running "
                "and that it can be reached from outside your home network."
            ) from error
        try:
            return json.loads(body)
        except ValueError as error:
            raise UnreachableServer(
                "Your media server answered something that could not be read, "
                "so check that the address points at Jellyfin."
            ) from error


def _read_bounded(response, deadline: float) -> bytes:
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
        if size > MAX_PAGE_BYTES:
            raise UnreachableServer(_too_much())
        if time.monotonic() > deadline:
            raise UnreachableServer(_too_slow())
    return b"".join(read)
