"""The pictures that stand in for an account that has none of its own.

Files rather than shapes drawn in the page, at addresses that never change: the
one for an account of MovieBuff also goes out as the picture of a member who
chose none (:mod:`fedi.actors.document`), and every server that keeps a copy of
it fetches it again only when told the profile changed.
"""

from collections.abc import Container
from urllib.parse import urlparse

from django.conf import settings
from django.templatetags.static import static

# A square PNG, because Mastodon shows no SVG as a picture; and the mark sits
# inside the circle a round crop keeps, because most readers draw one.
MOVIEBUFF_STAND_IN = "img/avatar-default.png"
# Drawn here only, never sent: nobody chose it as their picture.
FEDIVERSE_STAND_IN = "img/avatar-fediverse.svg"


def stand_in_for(handle: str, moviebuff_hosts: Container[str]) -> str:
    """Return the address of what stands in for the picture of the account ``handle`` names.

    The MovieBuff mark for an account of this server or of another MovieBuff,
    the Fediverse's for any other. ``moviebuff_hosts`` is only looked into for
    an account elsewhere, so a lazy set costs nothing on a page of our own.
    """
    host = _host_of(handle)
    if host and host != _here() and host not in (moviebuff_hosts or ()):
        return static(FEDIVERSE_STAND_IN)
    return static(MOVIEBUFF_STAND_IN)


def _here() -> str:
    """Return this server's host, which some handles of our own accounts spell out."""
    return urlparse(settings.ACTIVITYPUB_DOMAIN).hostname or ""


def _host_of(handle: str) -> str:
    """Return the server in ``@name@server``, none for one of ours (``@name``).

    An account whose address held no name to write a handle with is named by
    that address, or by its server alone (``server``), and the server is read
    off either.
    """
    if "://" in handle:
        return urlparse(handle).hostname or ""
    if handle and not handle.startswith("@"):
        return handle
    _, at, host = handle.lstrip("@").partition("@")
    return host if at else ""
