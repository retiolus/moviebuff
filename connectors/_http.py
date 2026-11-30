"""A defensive fetch for the rating clients and the poster reader: bounded, an answer or ``None``.

The cap counts raw wire bytes: gzip expands ~1000:1, so capping the decoder's output caps nothing.
"""

from __future__ import annotations

import json as _json
from collections.abc import Mapping
from dataclasses import dataclass
from typing import Any

import requests
import urllib3

# A rating payload is a few kilobytes: past this the remote would be deciding our memory use.
MAX_BYTES = 512 * 1024
CONNECT_TIMEOUT = 3.05
READ_TIMEOUT = 5

# Read in pieces so the cap is checked while the body arrives.
READ_CHUNK = 64 * 1024


@dataclass(frozen=True)
class Answer:
    """What a host said: its status, its headers, and a body held under the cap."""

    status: int
    headers: Mapping[str, str]
    body: bytes


def fetch(
    method: str,
    url: str,
    *,
    headers: dict[str, str] | None = None,
    data: Any = None,
    json: Any = None,
    timeout: tuple[float, float] = (CONNECT_TIMEOUT, READ_TIMEOUT),
    max_bytes: int = MAX_BYTES,
) -> Answer | None:
    """Return what the host answered, whatever the status, or ``None`` on any failure.

    Unlike :func:`request_json` it keeps status and headers, to tell a refusal from an outage.
    """
    try:
        with requests.request(
            method,
            url,
            # Identity last, so it wins: a body expanded before counting lets the far side size
            # it.
            headers={**(headers or {}), "Accept-Encoding": "identity"},
            data=data,
            json=json,
            timeout=timeout,
            stream=True,
            allow_redirects=False,
        ) as response:
            length = response.headers.get("Content-Length")
            if length is not None and length.isdigit() and int(length) > max_bytes:
                return None
            body = _read_capped(response, max_bytes)
            if body is None:
                return None
            return Answer(response.status_code, response.headers, body)
    # The body is read off urllib3 directly: a cut connection raises urllib3's error, which
    # requests never wraps.
    except (requests.RequestException, urllib3.exceptions.HTTPError):
        return None


def request_json(
    method: str,
    url: str,
    *,
    headers: dict[str, str] | None = None,
    json: Any = None,
    timeout: tuple[float, float] = (CONNECT_TIMEOUT, READ_TIMEOUT),
    max_bytes: int = MAX_BYTES,
) -> Any | None:
    """Return the decoded JSON body, or ``None`` on any failure: a bad third party must not cost a
    worker.
    """
    answer = fetch(method, url, headers=headers, json=json, timeout=timeout, max_bytes=max_bytes)
    if answer is None or answer.status != 200:
        return None
    try:
        return _json.loads(answer.body)
    except ValueError:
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
    """The raw body, bounded as :func:`fetch`, or ``None``; only ``content_types`` when given."""
    answer = fetch(method, url, headers=headers, json=json, timeout=timeout, max_bytes=max_bytes)
    if answer is None or answer.status != 200:
        return None
    kind = answer.headers.get("Content-Type", "").split(";")[0].strip()
    if content_types and kind not in content_types:
        return None
    return answer.body


def _read_capped(response, max_bytes: int) -> bytes | None:
    """Read an answer a piece at a time, giving up the moment it passes the cap.

    Nothing is decoded: the count is what the far side sent, not what it agreed to expand to.
    """
    read = []
    size = 0
    for chunk in response.raw.stream(READ_CHUNK, decode_content=False):
        size += len(chunk)
        if size > max_bytes:
            return None
        read.append(chunk)
    return b"".join(read)
