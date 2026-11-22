"""Read a member's own Jellyfin library at an address only they can give.

Bounded by a page cap, a whole-fetch deadline and capped bodies (:mod:`connectors.media_server`).
"""

from __future__ import annotations

import re
import time
from urllib.parse import urlencode

from .media_server import (
    Refusal,
    ServerRefused,
    UnreachableServer,
    checked_base_url,
    fetch_json,
)

# Jellyfin is often a small machine on a home uplink: more patience than a commercial API.
CONNECT_TIMEOUT = 3.05
READ_TIMEOUT = 10
DEFAULT_TIMEOUT = (CONNECT_TIMEOUT, READ_TIMEOUT)

# A page of 200 items is a few hundred KB; the cap is there so the far side does not choose, not
# because we know the size.
MAX_PAGE_BYTES = 4 * 1024 * 1024

PAGE_SIZE = 200
ITEM_CAP = 10000

# Whole-fetch deadline: timeouts bound one read, not a server sending a byte every few seconds.
TOTAL_SECONDS = 60

# Only the fields matching needs; ``ChildCount`` on a season is the total played episodes count
# against.
ITEM_FIELDS = "ProviderIds,ParentIndexNumber,IndexNumber,ProductionYear,ChildCount"

# Five narrow questions: one "everything" fetch hit the cap in arbitrary order and lost viewings.
# Seasons carry ``ChildCount`` (else a started one looks finished); series come whole.
LIBRARY_PASSES = (
    {"includeItemTypes": "Movie", "isPlayed": "true"},
    {"includeItemTypes": "Movie", "isFavorite": "true"},
    {"includeItemTypes": "Series"},
    {"includeItemTypes": "Season"},
    {"includeItemTypes": "Episode", "isPlayed": "true"},
)

# Sent with every call, shown in the member's device list. Quick Connect refuses empty values.
CLIENT_NAME = "MovieBuff"
CLIENT_VERSION = "1"

# What may travel inside a quoted header value: stripped, not escaped, since real tokens are hex
# and a quote or line ending would end the header.
_UNQUOTABLE = re.compile(r'[\x00-\x1f\x7f"\\]')


def _header_safe(value) -> str:
    """Return a value that cannot end the quoted string it is about to sit in."""
    return _UNQUOTABLE.sub("", str(value or ""))


class JellyfinConnector:
    """Talk to a member's own Jellyfin server: Quick Connect and library read, for one import.

    The token is optional; ``device_id`` must stay the same across the Quick Connect exchange.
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
        """Say who is calling, and with whose token when there is one (left off, never sent
        empty).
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
        """Ask the member's server for a code to approve from inside it.

        ``401``: Quick Connect is switched off; ``404``/``405``: a server too old for this verb.
        """
        try:
            data = self._post("/QuickConnect/Initiate")
        except ServerRefused as refusal:
            if refusal.status in (401, 403):
                raise UnreachableServer(Refusal.QUICK_CONNECT_OFF) from refusal
            if refusal.status in (404, 405):
                raise UnreachableServer(Refusal.TOO_OLD) from refusal
            raise
        if not isinstance(data, dict) or not data.get("Secret") or not data.get("Code"):
            raise UnreachableServer(Refusal.NOT_JELLYFIN)
        return data

    def quick_connect_state(self, secret: str) -> dict | None:
        """Whether the member has approved the code yet, or ``None`` once it lapsed (Jellyfin
        drops a request after ten minutes: ``404``).
        """
        try:
            data = self._get("/QuickConnect/Connect", {"secret": secret})
        except ServerRefused as refusal:
            if refusal.status == 404:
                return None
            raise
        return data if isinstance(data, dict) else None

    def claim_quick_connect(self, secret: str) -> tuple[str, str]:
        """Trade an approved code for an access token and the account id; once only, the server
        forgets the request.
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
            raise UnreachableServer(Refusal.CODE_NOT_HONOURED)
        return token, user_id

    def sign_out(self) -> None:
        """Hand the token back so a one-off import stays one-off; failure is ignored."""
        try:
            self._post("/Sessions/Logout")
        except UnreachableServer:
            return

    def whoami(self) -> dict | None:
        """Return the account the token belongs to, or ``None`` if the reply is not an account."""
        data = self._get("/Users/Me")
        return data if isinstance(data, dict) else None

    def library(self, user_id: str, *, page: int = PAGE_SIZE, cap: int = ITEM_CAP) -> list[dict]:
        """Return what a member has touched in their library (see :data:`LIBRARY_PASSES`).

        The cap counts rows the far side sent, not kept: else junk would be asked for forever.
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
        """Read one of the five questions to its end, and say what it cost (rows sent)."""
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

        Asked at ``/Items?userId=``: ``/Users/{id}/Items`` is obsolete.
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
            raise UnreachableServer(Refusal.NOT_JELLYFIN)
        return found

    def _get(self, path: str, params: dict | None = None, *, deadline: float | None = None):
        """Read one JSON document from the member's server."""
        return self._call("GET", path, params=params, deadline=deadline)

    def _post(self, path: str, body: dict | None = None, *, deadline: float | None = None):
        """Send one JSON document and read the answer; a body of ``None`` posts nothing."""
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
        """Fetch one JSON document, bounded, and say why when it does not come."""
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
        )
