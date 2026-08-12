"""The one list the site navigates by.

Everything that names a destination reads from here: the bar at the top of
every page, and the long-press menu of the installed app. They used to be two
lists that happened to agree, and by the time anybody looked they no longer
did — the launcher offered a timeline the bar had replaced, because adding the
item to one of them was never adding it to the other.

An entry says where it goes, who it is for, and which pages count as being
there. Nothing else in the site is allowed to know those three things.
"""

from collections.abc import Callable
from dataclasses import dataclass, field
from typing import Any

from django.urls import reverse
from django.utils.translation import gettext_lazy as _

# Who an entry is drawn for. A site that lets a stranger read a movie page and
# refuses to say so in its own bar is hiding the only thing it has to offer.
EVERYONE = "everyone"
MEMBERS = "members"
GUESTS = "guests"


@dataclass(frozen=True)
class NavItem:
    """One destination in the bar."""

    key: str
    label: Any
    url_name: str
    icon: str = ""
    audience: str = EVERYONE
    # Which page the entry stands on, beyond the one it links to. Kept narrow
    # on purpose: an entry that claims a page it cannot take you back to says
    # you are somewhere you are not. Pages with no entry of their own say where
    # they are in the breadcrumb instead.
    current_on: tuple[str, ...] = ()
    # Only for an address that differs per reader — your own page. Called with
    # the request, returns the arguments to reverse the route with.
    args: Callable[[Any], list] | None = field(default=None, repr=False)

    def is_for(self, user) -> bool:
        if self.audience == MEMBERS:
            return user.is_authenticated
        if self.audience == GUESTS:
            return not user.is_authenticated
        return True


# Two entries share the key "feed" and the same word on screen, because to a
# reader it is one destination that means the nearest thing it can: the people
# you follow once there are any, this server while there are none.
PRIMARY_NAV_ITEMS: tuple[NavItem, ...] = (
    NavItem(
        key="movies",
        label=_("Movies"),
        url_name="actor",
        icon="bi-collection-play",
        audience=MEMBERS,
        args=lambda request: [request.user.username],
    ),
    # Open to everyone, the way a movie page is: a show shared out of a federated
    # instance lands on the catalogue, not a login form. The detail pages have no
    # entry of their own, so the bar stays lit on them through current_on.
    NavItem(
        key="tv",
        label=_("TV"),
        url_name="tv_home",
        icon="bi-tv",
        audience=EVERYONE,
        current_on=("tv_search", "tv_show", "tv_season", "tv_episode", "tv_log"),
    ),
    NavItem(
        key="feed",
        label=_("Feed"),
        url_name="subscribed_timeline",
        icon="bi-broadcast",
        audience=MEMBERS,
        current_on=("local_timeline",),
    ),
    NavItem(
        key="feed",
        label=_("Feed"),
        url_name="local_timeline",
        icon="bi-broadcast",
        audience=GUESTS,
    ),
    # A notifications entry belongs here, between the feed and the account, the
    # day a reply reaches the person it answers. The replies, follows, likes and
    # shares are all recorded already; nothing reads them back yet. Leaving the
    # room for it in the list is what stops the next section from being nailed
    # to the side of the bar the way "Subscribed" was.
)


# What the launcher offers on a long press. The same destinations as the bar —
# a manifest is written once for everybody, so where the bar sends a reader to
# their own page by name, this sends them to the address that stands for it.
SHORTCUT_ITEMS: tuple[dict, ...] = (
    {
        "key": "movies",
        "url_name": "my_movies",
        "name": _("My movies"),
        "short_name": _("Movies"),
    },
    {
        "key": "tv",
        "url_name": "tv_home",
        "name": _("TV shows"),
        "short_name": _("TV"),
    },
    {
        "key": "feed",
        "url_name": "subscribed_timeline",
        "name": _("What people are watching"),
        "short_name": _("Feed"),
    },
)


def items_for(request) -> list[dict]:
    """Return the bar as the given request should see it."""
    resolved = []
    current_url_name = getattr(request.resolver_match, "url_name", None)
    for item in PRIMARY_NAV_ITEMS:
        if not item.is_for(request.user):
            continue
        url = reverse(item.url_name, args=item.args(request) if item.args else None)
        # An entry whose address is the reader's own page is only current when
        # the page being read is theirs: on somebody else's movies the entry
        # links away, and saying otherwise would make the bar lie about whose
        # page this is.
        current = url == request.path or current_url_name in item.current_on
        resolved.append(
            {
                "key": item.key,
                "label": item.label,
                "icon": item.icon,
                "url": url,
                "current": current,
            }
        )
    return resolved
