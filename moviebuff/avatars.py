"""The pictures that stand in for an account with none of its own, at addresses that never change.

The MovieBuff one also goes out as the picture of a member who chose none.
"""

from collections.abc import Container
from urllib.parse import urlparse

from django.conf import settings
from django.templatetags.static import static

# A square PNG, since Mastodon shows no SVG as a picture; the mark sits inside the circle a round
# crop keeps.
MOVIEBUFF_STAND_IN = "img/avatar-default.png"
# Drawn here only, never sent: nobody chose it.
FEDIVERSE_STAND_IN = "img/avatar-fediverse.svg"


def stand_in_for(handle: str, moviebuff_hosts: Container[str]) -> str:
    """Return the address of what stands in for the picture of the account ``handle`` names.

    ``moviebuff_hosts`` is only consulted for an account elsewhere, so a lazy set costs nothing.
    """
    host = _host_of(handle)
    if host and host != _here() and host not in (moviebuff_hosts or ()):
        return static(FEDIVERSE_STAND_IN)
    return static(MOVIEBUFF_STAND_IN)


def _here() -> str:
    return urlparse(settings.ACTIVITYPUB_DOMAIN).hostname or ""


def _host_of(handle: str) -> str:
    """Return the server in ``@name@server`` (a bare ``server`` too), none for one of ours."""
    if "://" in handle:
        return urlparse(handle).hostname or ""
    if handle and not handle.startswith("@"):
        return handle
    _, at, host = handle.lstrip("@").partition("@")
    return host if at else ""
