"""A small, defensive fetch shared by the rating clients and the poster reader.

A rating badge is a nicety and the servers behind it are somebody else's, so the
whole of this module exists to keep either of those facts from costing this one a
worker. Every call is bounded three ways — a connect and read timeout, a body
capped while it arrives, and a single host with no redirect to follow — and the
caller is handed either the answer or ``None``, never an exception to think about.

What the cap counts is bytes as they came off the wire, which is the only number
that means anything. Asking a host for a compressed answer and then capping what
comes out of the decoder caps nothing at all: gzip runs to about a thousand to
one, so half a megabyte of agreed-to-be-small answer is half a gigabyte of memory
before anything here has had the chance to object, and the ``Content-Length``
that was meant to catch it counts the compressed side too. So the request asks
for ``identity``, and the body is read undecoded, a piece at a time, and dropped
the moment it passes the cap.

A host that compresses regardless of what was asked hands back bytes that will
not parse, and an answer that will not parse is already ``None`` here. That is
what lets this module read as strictly as it does: the strict reading has nowhere
worse to land than the failure the caller was already written for.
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

# Read in pieces, so that the cap is asked about while the body is still arriving
# rather than once all of it is already here.
READ_CHUNK = 64 * 1024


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
            # Identity last, so it wins over whatever a caller asked for: the
            # encoding is not a preference here but the reason the cap below
            # means anything, and a body that has to be expanded before it can
            # be counted is one the far side has already been allowed to size.
            headers={**(headers or {}), "Accept-Encoding": "identity"},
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
            body = _read_capped(response, max_bytes)
            if body is None:
                return None
        return _json.loads(body)
    except (requests.RequestException, ValueError):
        return None


def request_bytes(
    method: str,
    url: str,
    *,
    headers: dict[str, str] | None = None,
    json: Any = None,
    timeout: tuple[float, float] = (CONNECT_TIMEOUT, READ_TIMEOUT),
    max_bytes: int = MAX_BYTES,
    content_types: tuple[str, ...] = (),
) -> bytes | None:
    """Return the raw body, bounded the same three ways, or ``None`` on any failure.

    ``content_types``, when given, are the only types of answer taken.
    """
    try:
        with requests.request(
            method,
            url,
            headers={**(headers or {}), "Accept-Encoding": "identity"},
            json=json,
            timeout=timeout,
            stream=True,
            allow_redirects=False,
        ) as response:
            if response.status_code != 200:
                return None
            kind = response.headers.get("Content-Type", "").split(";")[0].strip()
            if content_types and kind not in content_types:
                return None
            length = response.headers.get("Content-Length")
            if length is not None and length.isdigit() and int(length) > max_bytes:
                return None
            return _read_capped(response, max_bytes)
    except requests.RequestException:
        return None


def _read_capped(response, max_bytes: int) -> bytes | None:
    """Read an answer a piece at a time, or give up the moment it passes the cap.

    The size has to be asked about while the body is still arriving. A size asked
    about afterwards is a size already held, which is the whole of what the cap
    was for, and nothing on the way in is decoded — so what is counted is what
    the far side actually sent rather than what it agreed to expand to.
    """
    read = []
    size = 0
    for chunk in response.raw.stream(READ_CHUNK, decode_content=False):
        size += len(chunk)
        if size > max_bytes:
            return None
        read.append(chunk)
    return b"".join(read)
