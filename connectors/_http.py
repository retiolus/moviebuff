"""A small, defensive JSON fetch shared by the rating clients.

Every call to a third party is bounded three ways — a connect/read timeout, a
capped response body, and a single host with no redirects to follow — so a slow
or oversized answer can never hold a worker or exhaust memory.
"""

from __future__ import annotations

import json as _json
from typing import Any

import requests

# A rating payload is a few kilobytes; anything past this is not one, and reading
# it whole would be the remote deciding how much memory we spend.
MAX_BYTES = 512 * 1024
CONNECT_TIMEOUT = 3.05
READ_TIMEOUT = 5


def request_json(
    method: str,
    url: str,
    *,
    headers: dict[str, str] | None = None,
    json: Any = None,
    timeout: tuple[float, float] = (CONNECT_TIMEOUT, READ_TIMEOUT),
    max_bytes: int = MAX_BYTES,
) -> Any | None:
    """Return the decoded JSON body, or ``None`` on any failure.

    Rating data is a nicety: a client that raised would turn a third party's bad
    day into ours, so every timeout, transport error, oversize body or unparsable
    answer resolves to ``None`` and the badge simply does not show.
    """
    try:
        with requests.request(
            method,
            url,
            headers=headers,
            json=json,
            timeout=timeout,
            stream=True,
            allow_redirects=False,
        ) as response:
            if response.status_code != 200:
                return None
            length = response.headers.get("Content-Length")
            if length is not None and length.isdigit() and int(length) > max_bytes:
                return None
            body = response.raw.read(max_bytes + 1, decode_content=True)
            if len(body) > max_bytes:
                return None
        return _json.loads(body)
    except (requests.RequestException, ValueError):
        return None
