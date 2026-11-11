"""Reading a member's own Jellyfin library, at an address only they can give.

The address is a member's, and so is checked before anything is dialled: see
:mod:`connectors.media_server`, which holds the guard and the bounded read every
client of a member's own server shares, and says why each of them is there.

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

import re
import time
from urllib.parse import urlencode

from .media_server import (
    ServerRefused,
    UnreachableServer,
    checked_base_url,
    fetch_json,
)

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
        """Fetch one JSON document, bounded, and say plainly when it does not come."""
        url = f"{self.base_url}{path}"
        if params:
            url = f"{url}?{urlencode(params)}"
        return fetch_json(
            method,
            url,
            addresses=self.addresses,
            headers={"Authorization": self._authorization()},
            body=body,
            timeout=self.timeout,
            deadline=deadline if deadline is not None else time.monotonic() + TOTAL_SECONDS,
            max_bytes=MAX_PAGE_BYTES,
            unreachable=(
                f"Nothing answered at {self.base_url}, so check that the server is running "
                "and that it can be reached from outside your home network."
            ),
            unreadable=(
                "Your media server answered something that could not be read, "
                "so check that the address points at Jellyfin."
            ),
            too_slow=(
                "Your media server took too long to send its library, so save it from your "
                "own browser and upload the file instead."
            ),
        )
