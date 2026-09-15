"""Reading a member's own Jellyfin library, at an address only they can give.

Every other client in this directory dials one service, at one address this
project picked and vetted years ago. This one dials whatever a member typed into
a form, which makes it the only outbound call on this server whose target is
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
import re
import socket
import threading
import time
from urllib.parse import urlencode, urlparse

import requests

from moviebuff import dialling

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

# The fields are the ones matching needs and nothing else, because everything
# asked for here is paid for in bytes on somebody's home connection.
# ``ChildCount`` is the one that is not about matching: on a season row it is how
# many episodes that season holds, which is the figure a run of played episodes
# has to be counted against and which nothing else in the answer states.
ITEM_FIELDS = "ProviderIds,ParentIndexNumber,IndexNumber,ProductionYear,ChildCount"

# What is asked for, in the order it is asked for, and it is five narrow
# questions rather than one wide one.
#
# The wide one used to be "everything in the library", which is mostly things
# nobody has touched: a member with four hundred series has tens of thousands of
# episode rows, of which the interesting ones are the ones they played. All of it
# came down somebody's home uplink to be thrown away here, and — worse — the cap
# that bounds this fell in whatever order the server happened to list things, so
# a large library was truncated somewhere arbitrary and the viewings past that
# point were silently missing.
#
# Narrowing has one trap, and the last two entries are the answer to it. A season
# is watched when *every* episode of it has been played, so asking only for
# played episodes would make every started season look finished — the count and
# the total would be the same number. So the seasons are asked for in their own
# right, where ``ChildCount`` states the total outright, and the played episodes
# are counted against that. The series come down whole for a related reason: a
# series only half watched is not itself played or starred, so no narrowed
# question would return it, and without its row a season has no catalogue number
# to be matched by. Both are the library's skeleton and are small beside its
# episodes.
#
# The order is what the shared budget is spent in. If a library is large enough
# to run out, what should survive is what a member is most likely to miss.
LIBRARY_PASSES = (
    {"includeItemTypes": "Movie", "isPlayed": "true"},
    {"includeItemTypes": "Movie", "isFavorite": "true"},
    {"includeItemTypes": "Series"},
    {"includeItemTypes": "Season"},
    {"includeItemTypes": "Episode", "isPlayed": "true"},
)

# Who this server says it is, sent with every call rather than only where it is
# demanded. Jellyfin keeps these against the session a token belongs to and shows
# them in a member's own device list, so saying them is what turns an anonymous
# request into something they can recognise — and, more to the point, something
# they can cut off from their side without asking anybody.
#
# Quick Connect is where they stop being a courtesy. The server refuses to open a
# request unless the client, the device, the device id and the version are all
# there and none of them is empty, and the first three are what a member reads on
# the screen where they approve it. A blank there is somebody being asked to
# authorise nothing in particular.
CLIENT_NAME = "MovieBuff"
CLIENT_VERSION = "1"

# What may travel inside a quoted header value. The token is typed in by a
# member, and the header it goes into is a list of quoted strings — so a value
# carrying a quote or a line ending would not be a value at all, it would be the
# rest of the header. Stripped rather than escaped, and narrowly: every real
# Jellyfin token is hex, so nothing legitimate is touched, and anything that
# would need escaping was never going to authenticate anyway.
_UNQUOTABLE = re.compile(r'[\x00-\x1f\x7f"\\]')


def _header_safe(value) -> str:
    """Return a value that cannot end the quoted string it is about to sit in."""
    return _UNQUOTABLE.sub("", str(value or ""))


class UnreachableServer(Exception):
    """A member's media server could not be used, and why, in one sentence."""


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

    def __init__(self, message: str, status: int):
        super().__init__(message)
        self.status = status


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
            raise UnreachableServer(
                f"The address {host} points at a private network that this server cannot reach, "
                "so a media server it can import from has to be one reachable from the internet."
            )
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
    addresses = _reachable_addresses(host, port or (443 if parsed.scheme == "https" else 80))
    # A resolved IPv6 host comes back from urlparse without its brackets, and the
    # colons in it would be read as a port if they went back in bare.
    netloc = f"[{host}]" if ":" in host else host
    if port:
        netloc = f"{netloc}:{port}"
    return f"{parsed.scheme}://{netloc}{parsed.path.rstrip('/')}", addresses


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
    """Talk to a member's own Jellyfin server: open a Quick Connect, read a library.

    Built for the backfill and nothing else. Live viewings arrive on their own as
    webhooks, so this makes no attempt to poll, to watch, or to hold anything
    between calls; the credentials it is given are used for the length of one
    import and are never written down.

    The token is optional, and its absence is a whole way of using this rather
    than an oversight. Quick Connect exists precisely for somebody who has no
    token and no way of making one — a member who is not the administrator of the
    Jellyfin they watch on cannot reach the page where keys are made — so the
    first two calls of that exchange are made with nothing but a name for who is
    calling. The token that comes back at the end of it is theirs, and is used the
    same way a typed one is.

    ``device`` and ``device_id`` are what a member sees when they approve the
    request and, afterwards, in the list of devices their server lets them revoke.
    They are given from outside because nothing in this package may read Django
    settings, and because the id has to be the same on the call that opens a Quick
    Connect and the calls that follow it: two ids are two devices, and the second
    one is a stranger.
    """

    def __init__(
        self,
        base_url: str,
        token: str = "",
        *,
        device: str = CLIENT_NAME,
        device_id: str = CLIENT_NAME,
        version: str = CLIENT_VERSION,
        timeout=DEFAULT_TIMEOUT,
    ):
        self.base_url, self.addresses = checked_base_url(base_url)
        self.token = (token or "").strip()
        self.device = device or CLIENT_NAME
        self.device_id = device_id or CLIENT_NAME
        self.version = version or CLIENT_VERSION
        self.timeout = timeout

    def _authorization(self) -> str:
        """Say who is calling, and — when there is one — with whose token.

        All four of the first fields have to be there and none of them may be
        empty: a Quick Connect request naming no device is refused outright,
        before the question of whether the feature is even on. The token is left
        off when there is none, rather than sent empty, because an empty token is
        a claim to be authenticated that the server would be right to reject.
        """
        said = [
            f'Client="{_header_safe(CLIENT_NAME)}"',
            f'Device="{_header_safe(self.device)}"',
            f'DeviceId="{_header_safe(self.device_id)}"',
            f'Version="{_header_safe(self.version)}"',
        ]
        if self.token:
            said.append(f'Token="{_header_safe(self.token)}"')
        return "MediaBrowser " + ", ".join(said)

    def open_quick_connect(self) -> dict:
        """Ask the member's server for a code, for them to approve from inside it.

        The half of a connection that needs no administrator. What comes back is
        a secret this server keeps and a short code the member reads off the page
        and types into their own Jellyfin, from a session they are already signed
        in to — so nothing that could open their account travels through anything
        they had to be given.

        A refusal is worth translating rather than passing on. ``401`` is the
        server saying Quick Connect is switched off, which is a thing an
        administrator turns back on; a ``404`` or ``405`` is a server old enough
        that this exchange was still made with a different verb, where the honest
        answer is that it cannot be done from here at all.
        """
        try:
            data = self._post("/QuickConnect/Initiate")
        except ServerRefused as refusal:
            if refusal.status in (401, 403):
                raise UnreachableServer(
                    "Your media server has Quick Connect switched off. Whoever administers it "
                    "turns it back on under Dashboard, then General."
                ) from refusal
            if refusal.status in (404, 405):
                raise UnreachableServer(
                    "Your media server is too old to be paired this way, so use an access "
                    "token instead."
                ) from refusal
            raise
        if not isinstance(data, dict) or not data.get("Secret") or not data.get("Code"):
            raise UnreachableServer(
                "Your media server answered something that is not a Quick Connect request, "
                "so check that the address points at Jellyfin."
            )
        return data

    def quick_connect_state(self, secret: str) -> dict | None:
        """Whether the member has approved the code yet, or ``None`` once it lapsed.

        Asked before the code is traded for a token, rather than reading the
        trade's own failure, because a server that has not been approved yet and
        one whose code ran out are two different sentences and only this call
        tells them apart cleanly. Jellyfin drops a request ten minutes after it
        was opened, which is the ``404``.
        """
        try:
            data = self._get("/QuickConnect/Connect", {"secret": secret})
        except ServerRefused as refusal:
            if refusal.status == 404:
                return None
            raise
        return data if isinstance(data, dict) else None

    def claim_quick_connect(self, secret: str) -> tuple[str, str]:
        """Trade an approved code for an access token and the account it belongs to.

        Once, and never twice: the server forgets the request as it hands the
        token over, so a second attempt with the same secret finds nothing. What
        comes back is an ordinary access token — the same thing every Jellyfin
        client holds — and the id of the member's own account, which spares them
        having to know it.
        """
        data = self._post("/Users/AuthenticateWithQuickConnect", {"Secret": secret})
        token = ""
        user_id = ""
        if isinstance(data, dict):
            token = str(data.get("AccessToken") or "")
            account = data.get("User")
            if isinstance(account, dict):
                user_id = str(account.get("Id") or "")
        if not token:
            raise UnreachableServer(
                "Your media server did not hand back a way in for that code, so start again."
            )
        return token, user_id

    def sign_out(self) -> None:
        """Hand the token back, so that using it once does not leave a way in standing.

        Politeness with a point. A token taken through Quick Connect goes on being
        a token after this server has finished with it, sitting in the member's
        device list until they think to revoke it; ending the session is how a
        one-off import stays one-off. Failure is ignored on purpose — the import
        has already happened, and there is nothing here worth turning into a
        sentence about a fetch that worked.
        """
        try:
            self._post("/Sessions/Logout")
        except UnreachableServer:
            return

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
        """Return what a member has touched in their library, as Jellyfin describes it.

        Not the library. What used to come back was every row a member could see,
        of which the great majority is things they own and have never opened, and
        the reading afterwards threw nearly all of it away. :data:`LIBRARY_PASSES`
        says which five questions replace that one and why the last two are asked
        without a narrowing.

        Paged, and stopping on the first page that comes back shorter than what
        was asked for, which is Jellyfin's way of saying there is no more. The
        cap is the real end of it: it bounds both the number of requests made to
        somebody's home server and the amount held here at once, and it is
        applied by asking for less rather than by fetching and discarding. It is
        shared across the five, because it is a bound on what this fetch costs
        and not on what any one question does.

        What the cap counts is what the far side sent, not what was worth
        keeping, and the difference is the whole of why it is a bound at all. A
        server answering every page with two hundred things that are not library
        rows leaves nothing kept, and a cap counting kept rows would ask it again
        for ever.

        Rows are deduplicated by the server's own id, since a film both played
        and starred answers two of the questions and is one film either way. A
        row that arrives without an id is kept as it is: it is not something this
        has ever seen from a real server, and dropping it here would be a second
        opinion about a judgement the reader downstream already makes.
        """
        page = max(1, min(page, cap))
        deadline = time.monotonic() + TOTAL_SECONDS
        kept: list[dict] = []
        seen: set[str] = set()
        room = cap
        for narrowing in LIBRARY_PASSES:
            if room <= 0:
                break
            room -= self._gather(
                user_id, narrowing, kept, seen, page=page, cap=room, deadline=deadline
            )
        return kept

    def _gather(self, user_id, narrowing, kept, seen, *, page, cap, deadline) -> int:
        """Read one of the five questions to its end, and say what it cost.

        What it cost is what the server sent, not what was worth keeping — the
        same figure the paging walks by, and the same reason: an entry passed
        over still took up a place in Jellyfin's numbering, and asking from the
        wrong index would skip the row that followed it.
        """
        start = 0
        while start < cap:
            wanted = min(page, cap - start)
            sent = self._page(user_id, narrowing, start, wanted, deadline)
            start += len(sent)
            for entry in sent:
                if not isinstance(entry, dict):
                    continue
                key = str(entry.get("Id") or "")
                if key:
                    if key in seen:
                        continue
                    seen.add(key)
                kept.append(entry)
            if len(sent) < wanted:
                break
        return start

    def _page(self, user_id: str, narrowing: dict, start: int, limit: int, deadline: float) -> list:
        """Return one page as the server sent it, refusing anything that is not a library.

        Asked at ``/Items`` with the account named beside the rest. The address
        this used to use, ``/Users/{id}/Items``, still answers but is marked
        obsolete in Jellyfin and has been dropped from the published schema; the
        account travelling as an ordinary parameter also takes it out of the path,
        where it had to be escaped by hand.
        """
        data = self._get(
            "/Items",
            {
                "userId": user_id,
                "recursive": "true",
                "fields": ITEM_FIELDS,
                "enableUserData": "true",
                "startIndex": start,
                "limit": limit,
                **narrowing,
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
        """Read one JSON document from the member's server."""
        return self._call("GET", path, params=params, deadline=deadline)

    def _post(self, path: str, body: dict | None = None, *, deadline: float | None = None):
        """Send one JSON document and read the answer.

        Only the Quick Connect exchange writes anything to a member's server, and
        what it writes is a request to be allowed in — nothing about their
        library, their viewings or their account is ever sent from here. A body
        of ``None`` posts nothing at all, which is what opening a request is.
        """
        return self._call("POST", path, body=body, deadline=deadline)

    def _call(
        self,
        method: str,
        path: str,
        *,
        params: dict | None = None,
        body: dict | None = None,
        deadline: float | None = None,
    ):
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
            "Authorization": self._authorization(),
        }
        if deadline is None:
            deadline = time.monotonic() + TOTAL_SECONDS
        try:
            with dialling.request(
                method,
                url,
                addresses=self.addresses,
                headers=headers,
                json=body,
                timeout=self.timeout,
                stream=True,
                allow_redirects=False,
            ) as response:
                if response.status_code != 200:
                    raise ServerRefused(_answered_badly(response.status_code), response.status_code)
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
