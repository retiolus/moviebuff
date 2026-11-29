"""Reading a member's history off Plex: their account at plex.tv, and their servers.

A server's addresses come from plex.tv, not the member, and are guarded like a typed one.
"""

from __future__ import annotations

import logging
import re
import time
from dataclasses import dataclass
from urllib.parse import urlencode, urlparse

from .media_server import (
    Refusal,
    ServerRefused,
    UnreachableServer,
    checked_base_url,
    fetch_json,
)

logger = logging.getLogger(__name__)

PLEX_TV = "https://plex.tv"
CLIENTS = "https://clients.plex.tv"
DISCOVER = "https://discover.provider.plex.tv"
# Undocumented GraphQL the Plex app reads history, grades and reviews from.
COMMUNITY = "https://community.plex.tv"
METADATA = "https://metadata.provider.plex.tv"
AUTH_APP = "https://app.plex.tv/auth#?"

WEBHOOKS = "/api/v2/user/webhooks"
# What an account's subscription lists when Plex lets it have webhooks.
WEBHOOKS_FEATURE = "webhooks"

PRODUCT = "MovieBuff"
VERSION = "1"

CONNECT_TIMEOUT = 3.05
# A server read through the relay is a home machine behind Plex's own proxy.
READ_TIMEOUT = 20
DEFAULT_TIMEOUT = (CONNECT_TIMEOUT, READ_TIMEOUT)

MAX_PAGE_BYTES = 4 * 1024 * 1024
# Bounds travel in headers, a hundred at most: discover.provider.plex.tv answers 400 to 200 in
# the address.
PAGE_SIZE = 100
# Shared by everything read off one server.
ITEM_CAP = 20000
# The relay is slow by design, and a large library is fifty pages of it.
SERVER_SECONDS = 180
ACCOUNT_SECONDS = 30
WATCHLIST_CAP = 2000
ACTIVITY_CAP = 5000
# The community API's largest page, and the catalogue's largest batch.
ACTIVITY_PAGE = 100
CATALOGUE_BATCH = 50
# Plex's own ids: hexadecimal, so nothing can change the path they are glued into.
_PLEX_ID = re.compile(r"^[0-9a-f]{8,40}$")
# Addresses tried per server: plex.tv's list is somebody else's answer, each try a connection.
MAX_ADDRESSES = 4

# What Plex numbers each kind of library item as, in a section's listing.
MOVIE_TYPE = 1
SHOW_TYPE = 2
EPISODE_TYPE = 4

# What matching and dating need of an item; the rest of a listing is dropped.
KEPT_FIELDS = (
    "ratingKey",
    "key",
    "type",
    "title",
    "year",
    "viewCount",
    "lastViewedAt",
    "userRating",
    "Guid",
    "grandparentRatingKey",
    "grandparentKey",
    "grandparentTitle",
    "parentIndex",
    "index",
    "historyKey",
    "viewedAt",
    "accountID",
    "originallyAvailableAt",
)

# Control characters would let a value start a header of its own.
_UNSENDABLE = re.compile(r"[\x00-\x1f\x7f]")

# A server's owner is account 1 on it, which is how its history names them.
OWNER_ACCOUNT = "1"


class SignInLapsed(UnreachableServer):
    """Plex has forgotten the PIN, or never had it approved."""


@dataclass
class Budget:
    """What a whole reading may still spend: until when, and how many items."""

    deadline: float
    room: int


def auth_url(client_id: str, code: str, *, forward_url: str) -> str:
    """Return the address of Plex's sign-in page for a PIN, coming back to ``forward_url``."""
    return AUTH_APP + urlencode(
        {
            "clientID": client_id,
            "code": code,
            "context[device][product]": PRODUCT,
            "forwardUrl": forward_url,
        }
    )


def _sendable(value) -> str:
    return _UNSENDABLE.sub("", str(value or ""))


class _Caller:
    """What both halves share: who this server says it is, and one bounded call."""

    def __init__(self, client_id: str, token: str = "", *, device: str = PRODUCT, timeout=None):
        self.client_id = client_id
        self.token = (token or "").strip()
        self.device = device or PRODUCT
        self.timeout = timeout or DEFAULT_TIMEOUT
        self._addresses: dict[str, tuple[str, list[str]]] = {}
        # A listing stopped by its cap, not because the far side had no more.
        self.cut_short = False

    def _headers(self) -> dict[str, str]:
        """Say who is calling, as Plex lists it in the member's own devices."""
        said = {
            "X-Plex-Client-Identifier": _sendable(self.client_id),
            "X-Plex-Product": PRODUCT,
            "X-Plex-Version": VERSION,
            "X-Plex-Device-Name": _sendable(self.device),
        }
        if self.token:
            said["X-Plex-Token"] = _sendable(self.token)
        return said

    def _where(self, origin: str) -> tuple[str, list[str]]:
        """Check an origin once and keep what was judged for every call to it."""
        if origin not in self._addresses:
            self._addresses[origin] = checked_base_url(origin)
        return self._addresses[origin]

    def _call(self, method, origin, path, params=None, *, deadline, page=None, body=None):
        base, addresses = self._where(origin)
        url = f"{base}{path}"
        if params:
            url = f"{url}?{urlencode(params)}"
        try:
            return fetch_json(
                method,
                url,
                addresses=addresses,
                headers={**self._headers(), **_paging(page)},
                body=body,
                timeout=self.timeout,
                deadline=deadline,
                max_bytes=MAX_PAGE_BYTES,
            )
        except ServerRefused:
            raise
        except UnreachableServer as error:
            # The shared reason asks a member to check an address they typed;
            # nobody typed this one, Plex handed it out.
            if error.reason == Refusal.UNREADABLE:
                raise UnreachableServer(Refusal.PLEX_UNREADABLE) from error
            raise


class PlexAccount(_Caller):
    """The member's account at plex.tv: the sign-in, their servers, their watchlist."""

    def _call(self, *args, **kwargs):
        try:
            return super()._call(*args, **kwargs)
        except ServerRefused as refusal:
            # The shared reasons speak of a member's server; this is Plex itself.
            raise ServerRefused(refusal.status, Refusal.PLEX_REFUSED) from refusal
        except UnreachableServer as error:
            if error.reason in (Refusal.NO_ANSWER, Refusal.TOO_SLOW):
                raise UnreachableServer(Refusal.PLEX_AWAY) from error
            raise

    def _account(self, method, origin, path, params=None):
        return self._call(
            method,
            origin,
            path,
            params,
            deadline=time.monotonic() + ACCOUNT_SECONDS,
        )

    def open_pin(self) -> tuple[str, str]:
        """Ask plex.tv for a PIN, and return its number and the code the sign-in page shows."""
        data = self._account("POST", PLEX_TV, "/api/v2/pins", {"strong": "true"})
        pin_id = str(data.get("id") or "") if isinstance(data, dict) else ""
        code = str(data.get("code") or "") if isinstance(data, dict) else ""
        if not pin_id.isdigit() or not code:
            raise UnreachableServer(Refusal.PLEX_UNREADABLE)
        return pin_id, code

    def pin_token(self, pin_id: str) -> str:
        """Return the token a PIN carries once approved, or ``""``; ``404``: it lapsed."""
        if not str(pin_id).isdigit():
            raise SignInLapsed(Refusal.SIGN_IN_OVER)
        try:
            data = self._account("GET", PLEX_TV, f"/api/v2/pins/{pin_id}")
        except ServerRefused as refusal:
            if refusal.status == 404:
                raise SignInLapsed(Refusal.SIGN_IN_OVER) from refusal
            raise
        token = data.get("authToken") if isinstance(data, dict) else None
        return token if isinstance(token, str) else ""

    def servers(self) -> list[dict]:
        """Return the servers the account can watch on, each with its own token and addresses."""
        data = self._account(
            "GET",
            CLIENTS,
            "/api/v2/resources",
            {"includeHttps": "1", "includeRelay": "1", "includeIPv6": "1"},
        )
        if not isinstance(data, list):
            raise UnreachableServer(Refusal.PLEX_UNREADABLE)
        found = []
        for resource in data:
            if not isinstance(resource, dict):
                continue
            if "server" not in str(resource.get("provides") or "").split(","):
                continue
            server_id = str(resource.get("clientIdentifier") or "")
            if not server_id:
                continue
            found.append(
                {
                    "id": server_id[:64],
                    "name": str(resource.get("name") or "")[:120],
                    "owned": bool(resource.get("owned")),
                    "token": str(resource.get("accessToken") or ""),
                    "addresses": _addresses(resource.get("connections")),
                }
            )
        return found

    def watchlist(self, *, cap: int = WATCHLIST_CAP) -> list[dict]:
        """Return the films and series on the account's watchlist, as Plex describes them."""
        deadline = time.monotonic() + ACCOUNT_SECONDS
        kept: list[dict] = []
        start = 0
        while start < cap:
            size = min(PAGE_SIZE, cap - start)
            data = self._call(
                "GET",
                DISCOVER,
                "/library/sections/watchlist/all",
                {"includeCollections": "1", "includeExternalMedia": "1"},
                deadline=deadline,
                page=(start, size),
            )
            page = _metadata(data)
            if page is None:
                raise UnreachableServer(Refusal.PLEX_UNREADABLE)
            kept.extend(_slim(item) for item in page if isinstance(item, dict))
            start += len(page)
            if len(page) < size:
                break
        else:
            self.cut_short = True
        return kept

    def uuid(self) -> str:
        """Return the account's own identifier, which the community API is asked by."""
        if not getattr(self, "_uuid", ""):
            data = self._account("GET", PLEX_TV, "/api/v2/user")
            self._uuid = str(data.get("uuid") or "") if isinstance(data, dict) else ""
            if not self._uuid:
                raise UnreachableServer(Refusal.PLEX_UNREADABLE)
        return self._uuid

    def holder(self) -> dict:
        """Return who the account is, and whether its subscription's features include webhooks."""
        data = self._account("GET", PLEX_TV, "/api/v2/user")
        number = data.get("id") if isinstance(data, dict) else None
        if not isinstance(number, int) or isinstance(number, bool):
            raise UnreachableServer(Refusal.PLEX_UNREADABLE)
        features = _part(data, "subscription").get("features")
        name = data.get("username") or data.get("title")
        return {
            "id": str(number),
            "name": name[:120] if isinstance(name, str) else "",
            "webhooks": isinstance(features, list) and WEBHOOKS_FEATURE in features,
        }

    def webhooks(self) -> list[str]:
        """Return the addresses the account's webhooks are sent to."""
        data = self._account("GET", PLEX_TV, WEBHOOKS)
        if not isinstance(data, list):
            raise UnreachableServer(Refusal.PLEX_UNREADABLE)
        return [
            hook["url"]
            for hook in data
            if isinstance(hook, dict) and isinstance(hook.get("url"), str)
        ]

    def set_webhooks(self, urls: list[str]) -> None:
        """Replace the account's webhook addresses: the whole list, in the query string."""
        params = [("urls[]", url) for url in urls] or [("urls", "")]
        self._account("POST", PLEX_TV, WEBHOOKS, params)

    def history(self, *, cap: int = ACTIVITY_CAP) -> list[dict]:
        """Return what the member marked watched on Plex itself, newest first."""
        return [
            {"id": str(node.get("id") or ""), "date": node.get("date"), "item": _item(node)}
            for node in self._activity("watchHistory", _HISTORY, cap)
        ]

    def ratings(self, *, cap: int = ACTIVITY_CAP) -> list[dict]:
        """Return the grades the member gave on Plex, out of ten."""
        return [
            {"id": str(node.get("id") or ""), "rating": node.get("rating"), "item": _item(node)}
            for node in self._activity("ratingsV2", _RATINGS, cap)
        ]

    def reviews(self, *, cap: int = ACTIVITY_CAP) -> list[dict]:
        """Return the reviews the member published on Plex, each with its grade."""
        kept = []
        for node in self._activity("reviews", _REVIEWS, cap):
            if node.get("status") not in (None, "PUBLISHED"):
                continue
            rating = node.get("reviewRating", node.get("rating"))
            kept.append(
                {
                    "id": str(node.get("id") or ""),
                    "date": node.get("date"),
                    "rating": rating,
                    "message": node.get("message") if isinstance(node.get("message"), str) else "",
                    "spoiler": node.get("hasSpoilers") is True,
                    "item": _item(node),
                }
            )
        return kept

    def catalogue(self, plex_ids) -> tuple[dict[str, list], UnreachableServer | None]:
        """Return the catalogue numbers Plex's catalogue gives for each of its own ids.

        A batch refused keeps what the others named, with why the rest are missing.
        """
        wanted = list(
            dict.fromkeys(i for i in plex_ids if isinstance(i, str) and _PLEX_ID.match(i))
        )
        found: dict[str, list] = {}
        deadline = time.monotonic() + ACCOUNT_SECONDS
        for start in range(0, len(wanted), CATALOGUE_BATCH):
            batch = wanted[start : start + CATALOGUE_BATCH]
            try:
                data = self._call(
                    "GET",
                    METADATA,
                    f"/library/metadata/{','.join(batch)}",
                    deadline=deadline,
                )
            except UnreachableServer as error:
                found.pop("", None)
                return found, error
            for item in _metadata(data) or []:
                if isinstance(item, dict) and isinstance(item.get("Guid"), list):
                    found[str(item.get("ratingKey") or "")] = [
                        {"id": str(guid.get("id") or "")[:80]}
                        for guid in item["Guid"]
                        if isinstance(guid, dict)
                    ]
        found.pop("", None)
        return found, None

    def _activity(self, name, query, cap) -> list[dict]:
        """Read one of the account's lists to its end, a page at a time, up to ``cap``."""
        uuid = self.uuid()
        deadline = time.monotonic() + ACCOUNT_SECONDS
        kept: list[dict] = []
        after = None
        while len(kept) < cap:
            data = self._call(
                "POST",
                COMMUNITY,
                "/api",
                body={
                    "query": query,
                    "variables": {"uuid": uuid, "first": ACTIVITY_PAGE, "after": after},
                },
                deadline=deadline,
            )
            listed = _part(_part(_part(data, "data"), "user"), name)
            nodes = listed.get("nodes")
            if not isinstance(nodes, list) or (isinstance(data, dict) and data.get("errors")):
                raise UnreachableServer(Refusal.PLEX_UNREADABLE)
            kept.extend(node for node in nodes if isinstance(node, dict))
            page = _part(listed, "pageInfo")
            after = page.get("endCursor")
            if not page.get("hasNextPage") or not isinstance(after, str) or not nodes:
                break
        else:
            self.cut_short = True
        return kept[:cap]

    def sign_out(self) -> None:
        """End the token and take this server out of the member's devices, logging a failure.

        Ending the token alone leaves this server listed among the account's devices for good.
        """
        self._forget_device()
        self._quietly("DELETE", "/api/v2/users/signout", "A Plex token could not be ended")

    def _forget_device(self) -> None:
        try:
            devices = self._account("GET", PLEX_TV, "/api/v2/devices")
        except UnreachableServer as error:
            logger.warning("Plex did not list the devices: %s", type(error).__name__)
            return
        for device in devices if isinstance(devices, list) else []:
            if not isinstance(device, dict) or device.get("clientIdentifier") != self.client_id:
                continue
            number = device.get("id")
            if isinstance(number, int) and not isinstance(number, bool):
                self._quietly("DELETE", f"/devices/{number}.xml", "A Plex device stayed listed")

    def _quietly(self, method, path, failure) -> None:
        """Make a call whose answer says nothing worth reading, and log a refusal."""
        try:
            self._account(method, PLEX_TV, path)
        except ServerRefused as refusal:
            # Plex says it is done with a 204, which has nothing in it to read.
            if refusal.status != 204:
                logger.warning("%s: %s", failure, refusal.status)
        except UnreachableServer as error:
            # A 200 with nothing JSON in it is the same answer.
            if error.reason != Refusal.PLEX_UNREADABLE:
                logger.warning("%s: %s", failure, type(error).__name__)


class PlexServer(_Caller):
    """One Plex server, read with the token the account holds for it.

    ``cut_short``: a listing stopped because the room ran out, not because the server had no more.
    """

    def __init__(
        self, base_url: str, token: str, client_id: str, *, deadline=None, room=None, **kwargs
    ):
        super().__init__(client_id, token, **kwargs)
        self.base_url = self._where(base_url)[0]
        self.deadline = deadline if deadline is not None else time.monotonic() + SERVER_SECONDS
        self.room = room if room is not None else ITEM_CAP

    def _server(self, path, params=None, *, page=None):
        return self._call(
            "GET",
            self.base_url,
            path,
            params,
            page=page,
            deadline=self.deadline,
        )

    def sections(self) -> list[dict]:
        """Return the server's film and series libraries."""
        container = self._server("/library/sections")
        found = (container or {}).get("MediaContainer") if isinstance(container, dict) else None
        directories = found.get("Directory") if isinstance(found, dict) else None
        if not isinstance(directories, list):
            raise UnreachableServer(Refusal.PLEX_UNREADABLE)
        return [
            {"key": str(section.get("key")), "type": section.get("type")}
            for section in directories
            if isinstance(section, dict)
            and section.get("type") in ("movie", "show")
            and str(section.get("key") or "").isdigit()
        ]

    def library(self) -> dict:
        """Return every film and series, and the episodes played, as this server keeps them."""
        movies: list[dict] = []
        shows: list[dict] = []
        episodes: list[dict] = []
        for section in self.sections():
            if section["type"] == "movie":
                movies += self._items(section["key"], {"type": MOVIE_TYPE, "includeGuids": "1"})
            else:
                shows += self._items(section["key"], {"type": SHOW_TYPE, "includeGuids": "1"})
                episodes += self._items(section["key"], {"type": EPISODE_TYPE, "unwatched": "0"})
        return {"movies": movies, "shows": shows, "episodes": episodes}

    def history(self) -> list[dict]:
        """Return every play the owner made on this server, oldest first."""
        return self._paged(
            "/status/sessions/history/all",
            {"accountID": OWNER_ACCOUNT, "sort": "viewedAt:asc"},
        )

    def _items(self, section_key, params) -> list[dict]:
        return self._paged(f"/library/sections/{section_key}/all", params)

    def _paged(self, path, params) -> list[dict]:
        """Read a listing to its end or to what is left of the cap, which counts what was sent."""
        kept: list[dict] = []
        start = 0
        while self.room > 0:
            size = min(PAGE_SIZE, self.room)
            data = self._server(path, params, page=(start, size))
            page = _metadata(data)
            if page is None:
                raise UnreachableServer(Refusal.PLEX_UNREADABLE)
            kept.extend(_slim(item) for item in page if isinstance(item, dict))
            start += len(page)
            self.room -= len(page)
            if len(page) < size:
                break
        else:
            self.cut_short = True
        return kept


def read_server(
    server: dict, client_id: str, *, history: bool, budget: Budget | None = None, **kwargs
) -> dict:
    """Read one server the account listed, at the first of its addresses that answers.

    A refusal ends it: the next address is the same server. An owner's history has room of its own.
    """
    if budget is None:
        budget = Budget(time.monotonic() + SERVER_SECONDS, ITEM_CAP)
    ends = min(time.monotonic() + SERVER_SECONDS, budget.deadline)
    last = UnreachableServer(Refusal.NO_REMOTE_ACCESS)
    for address in (server.get("addresses") or [])[:MAX_ADDRESSES]:
        try:
            reader = PlexServer(
                address,
                server.get("token") or "",
                client_id,
                deadline=ends,
                room=budget.room,
                **kwargs,
            )
            read = reader.library()
        except ServerRefused as refusal:
            if refusal.status in (401, 403):
                raise UnreachableServer(Refusal.NOT_SHARED) from refusal
            last = refusal
            continue
        except UnreachableServer as error:
            last = error
            continue
        budget.room = reader.room
        cut = UnreachableServer(Refusal.LIBRARY_TOO_LARGE) if reader.cut_short else None
        read["history"] = None
        if history and server.get("owned"):
            reader.deadline = min(time.monotonic() + SERVER_SECONDS, budget.deadline)
            reader.room = ITEM_CAP
            reader.cut_short = False
            try:
                read["history"] = reader.history()
            except UnreachableServer as error:
                logger.info("A Plex server's history could not be read: %s", type(error).__name__)
                cut = cut or error
            if reader.cut_short:
                cut = cut or UnreachableServer(Refusal.HISTORY_TOO_LARGE)
        read["cut_short"] = cut
        return read
    raise last


def _addresses(connections) -> list[str]:
    """Return where a server may be dialled from here: public https addresses, the relay last."""
    direct: list[str] = []
    relayed: list[str] = []
    for connection in connections if isinstance(connections, list) else []:
        if not isinstance(connection, dict) or connection.get("local"):
            continue
        uri = str(connection.get("uri") or "")
        try:
            parsed = urlparse(uri)
        except ValueError:
            continue
        if parsed.scheme != "https" or not parsed.hostname:
            continue
        (relayed if connection.get("relay") else direct).append(uri[:200])
    return direct + relayed


_ITEM = """
fragment item on MetadataItem {
  id type title year index
  parent { id title index year }
  grandparent { id title year }
}
"""

_HISTORY = (
    """
query History($uuid: ID!, $first: PaginationInt!, $after: String) {
  user(id: $uuid) {
    watchHistory(first: $first, after: $after) {
      nodes { id date metadataItem { ...item } }
      pageInfo { hasNextPage endCursor }
    }
  }
}
"""
    + _ITEM
)

_RATINGS = (
    """
query Ratings($uuid: ID!, $first: PaginationInt!, $after: String) {
  user(id: $uuid) {
    ratingsV2(first: $first, after: $after) {
      nodes { id rating metadataItem { ...item } }
      pageInfo { hasNextPage endCursor }
    }
  }
}
"""
    + _ITEM
)

_REVIEWS = (
    """
query Reviews($uuid: ID!, $first: PaginationInt!, $after: String) {
  user(id: $uuid) {
    reviews(first: $first, after: $after) {
      nodes {
        ... on ActivityReview { id date reviewRating: rating hasSpoilers message status
                                metadataItem { ...item } }
        ... on ActivityWatchReview { id date reviewRating: rating hasSpoilers message status
                                     metadataItem { ...item } }
        ... on ActivityRating { id date rating metadataItem { ...item } }
        ... on ActivityWatchRating { id date rating metadataItem { ...item } }
      }
      pageInfo { hasNextPage endCursor }
    }
  }
}
"""
    + _ITEM
)


def _item(node) -> dict:
    """What a title the account names is kept as: its place, its name, and Plex's number."""
    item = _part(node, "metadataItem")
    parent = _part(item, "parent")
    grandparent = _part(item, "grandparent")
    return {
        "id": str(item.get("id") or "")[:64],
        "type": str(item.get("type") or "").lower(),
        "title": item.get("title") if isinstance(item.get("title"), str) else "",
        "year": item.get("year"),
        "index": item.get("index"),
        # A season's parent is its series, so the parent's name is kept as well.
        "parent": {
            "id": str(parent.get("id") or "")[:64],
            "title": parent.get("title") if isinstance(parent.get("title"), str) else "",
            "index": parent.get("index"),
            "year": parent.get("year"),
        },
        "grandparent": {
            "id": str(grandparent.get("id") or "")[:64],
            "title": grandparent.get("title") if isinstance(grandparent.get("title"), str) else "",
            "year": grandparent.get("year"),
        },
    }


def _part(record, key) -> dict:
    value = record.get(key) if isinstance(record, dict) else None
    return value if isinstance(value, dict) else {}


def _paging(page) -> dict[str, str]:
    if page is None:
        return {}
    start, size = page
    return {"X-Plex-Container-Start": str(start), "X-Plex-Container-Size": str(size)}


def _metadata(data) -> list | None:
    """Return the items of a Plex listing, or ``None`` when it is not one."""
    container = data.get("MediaContainer") if isinstance(data, dict) else None
    if not isinstance(container, dict):
        return None
    items = container.get("Metadata", [])
    return items if isinstance(items, list) else None


def _slim(item: dict) -> dict:
    return {field: item[field] for field in KEPT_FIELDS if field in item}
