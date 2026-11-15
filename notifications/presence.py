"""Whether a member has MovieBuff in front of them, on any of their devices.

A page in view asks for its counts every fifteen seconds (see
``partials/poll.html``), and each of those asks is taken as that page being
looked at. A page going out of view says so at once (``notifications/live.js``),
so a phone put down a moment ago is rung: waiting for its last ask to grow
stale held back every push sent in the minute after.

Kept per page, because a phone put down says nothing about a computer still
showing the site. Kept in the cache rather than on the profile: saving a
profile tells every follower it changed, and a column written four times a
minute per reader is a write nobody needs kept.
"""

import re
import time

from django.core.cache import cache

# Four polls' worth: a page that has not been heard from in a minute has gone,
# even if nothing said so.
WINDOW_S = 60

# What a page calls itself, chosen by the page; an ask without one is a page
# with no script, which never says it has gone.
_PAGE = re.compile(r"[A-Za-z0-9]{1,32}")


def page_named(value: str | None) -> str:
    """Return the name a page gave itself, or the one for a page that gave none."""
    return value if value and _PAGE.fullmatch(value) else ""


def _key(user_id: int) -> str:
    return f"notifications:in-view:{user_id}"


def _pages(user_id: int) -> dict[str, float]:
    now = time.time()
    pages = cache.get(_key(user_id)) or {}
    return {page: at for page, at in pages.items() if now - at < WINDOW_S}


def seen_in_view(user_id: int, page: str = "") -> None:
    """Note that this page of this member's is being looked at, now."""
    pages = _pages(user_id)
    pages[page] = time.time()
    cache.set(_key(user_id), pages, timeout=WINDOW_S)


def left_view(user_id: int, page: str = "") -> None:
    """Note that this page of this member's is no longer being looked at."""
    pages = _pages(user_id)
    pages.pop(page, None)
    if pages:
        cache.set(_key(user_id), pages, timeout=WINDOW_S)
    else:
        cache.delete(_key(user_id))


def in_view(user_id: int) -> bool:
    """Say whether one of this member's pages was looked at in the last minute."""
    return bool(_pages(user_id))
