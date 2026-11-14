"""TMDB's poster images, read as bytes for a picture drawn on this server.

Only ever from TMDB's own image host, at a path TMDB gave: an address built here
from a catalogue row, never one somebody typed, so there is nothing to point it
anywhere else.
"""

from __future__ import annotations

import re

from connectors._http import request_bytes

IMAGE_HOST = "https://image.tmdb.org/t/p/"
# A poster at the sizes asked for here is tens of kilobytes; this leaves room.
MAX_POSTER_BYTES = 1024 * 1024
POSTER_TYPES = ("image/jpeg", "image/png", "image/webp")
_PATH = re.compile(r"^/[A-Za-z0-9_-]+\.(jpg|jpeg|png|webp)$")


def poster(path: str, size: str = "w185") -> tuple[bytes, str] | None:
    """The poster at ``path`` and its type, or ``None`` when it cannot be read."""
    if not path or not _PATH.match(path):
        return None
    body = request_bytes(
        "GET", f"{IMAGE_HOST}{size}{path}", max_bytes=MAX_POSTER_BYTES, content_types=POSTER_TYPES
    )
    if body is None:
        return None
    return body, _kind(path)


def _kind(path: str) -> str:
    extension = path.rsplit(".", 1)[-1].lower()
    return {"png": "image/png", "webp": "image/webp"}.get(extension, "image/jpeg")
