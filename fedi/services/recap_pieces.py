"""What a recap's note carries besides its words, as this server reads it back.

Any server reads the note as a status with images; ``recap`` tells a MovieBuff peer to draw a recap.
"""

from __future__ import annotations

import re
from html import unescape
from urllib.parse import urlparse

from fedi.services.pieces import as_int, listed, plain_text
from fedi.utils_remote import peer_link

RECAP_FIELD = "recap"
IMAGE_TYPE = "Image"
# What Mastodon shows of a post's images; a peer sending more is read as far as that.
PICTURES_MOST = 4
# Mastodon's own limit on a picture's description.
DESCRIPTION_MOST = 1500
# Years a recap can be of: none before films were watched, none far ahead.
EARLIEST_YEAR, LATEST_YEAR = 1900, 2999
_LINK_LAST = re.compile(r'<p><a href="([^"]*)"[^>]*>[^<]*</a></p>\s*$')


# What a browser and Python split differently: an address holding one names no host here.
_AMBIGUOUS = re.compile(r"[\\@\x00-\x20\x7f]")


def _host(address: str) -> str:
    """The host of an ``https`` address, or ``""`` for any other or one read two ways."""
    if not peer_link(address) or _AMBIGUOUS.search(address):
        return ""
    parsed = urlparse(address)
    return (parsed.hostname or "").lower() if parsed.scheme == "https" else ""


def recap_in(note: dict) -> dict:
    """The recap a note shares, ``{"year", "href"}``, or ``{}``.

    Only a recap served where the note was written: a link elsewhere is just a link.
    """
    shared = note.get(RECAP_FIELD)
    if not isinstance(shared, dict):
        return {}
    year, href = as_int(shared.get("year")), shared.get("href")
    home = _host(note.get("id") or "")
    if year is None or not EARLIEST_YEAR <= year <= LATEST_YEAR or not home:
        return {}
    if not isinstance(href, str) or _host(href) != home:
        return {}
    return {"year": year, "href": href}


def recap_pictures(note: dict) -> list[dict]:
    """The pictures a recap's note carries that are served where the note was written."""
    home = _host(note.get("id") or "")
    found = []
    for item in listed(note.get("attachment")):
        url = item.get("url")
        if item.get("type") != IMAGE_TYPE or not isinstance(url, str) or _host(url) != home:
            continue
        if len(found) == PICTURES_MOST:
            break
        width, height = as_int(item.get("width")), as_int(item.get("height"))
        found.append(
            {
                "url": url,
                "description": plain_text(item.get("name"), DESCRIPTION_MOST),
                "wide": bool(width and height and width > height),
            }
        )
    return found


def without_the_link(content_html: str, href: str) -> str:
    """The post's words without the line that only links the recap, which the card shows apart."""
    last = _LINK_LAST.search(content_html)
    if last and unescape(last.group(1)) == href:
        return content_html[: last.start()]
    return content_html
