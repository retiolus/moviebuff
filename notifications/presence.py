"""Whether a member has MovieBuff in front of them, on any of their devices.

Kept per page, in the cache: a profile write would announce a change to every follower.
"""

import re
import time

from django.core.cache import cache

# Four polls' worth: a page unheard from in a minute has gone, even if nothing said so.
WINDOW_S = 60

# What a page calls itself; an ask without one is a page with no script, which never says it left.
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
    """Note that this page of this member's is not being looked at."""
    pages = _pages(user_id)
    pages.pop(page, None)
    if pages:
        cache.set(_key(user_id), pages, timeout=WINDOW_S)
    else:
        cache.delete(_key(user_id))


def in_view(user_id: int) -> bool:
    """Say whether one of this member's pages was looked at in the last minute."""
    return bool(_pages(user_id))
