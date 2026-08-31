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

# The one entry that carries a count. Named here because the answer that
# refreshes it has to build the same element ids the bar drew, and two places
# spelling the same word is how the launcher menu drifted from the bar.
NOTIFICATIONS = "notifications"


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
    # What is waiting behind the entry, when anything can be. Called with the
    # request and asked for a number. It hangs off the entry rather than being a
    # variable of its own so that the bar and the tab strip, which both draw
    # from this list and nothing else, show it without either of them having to
    # know which entry it belongs to.
    badge: Callable[[Any], int] | None = field(default=None, repr=False)

    def is_for(self, user) -> bool:
        if self.audience == MEMBERS:
            return user.is_authenticated
        if self.audience == GUESTS:
            return not user.is_authenticated
        return True


def _unread_notifications(request) -> int:
    """How many piles of notifications the reader has not been through.

    Imported where it is called: the bar is resolved while a template renders,
    and naming this at the top of the module would have the navigation import
    the notifications app on the way to importing the models it reads.
    """
    from notifications.selectors import unread_count

    return unread_count(request.user)


# Two entries share the key "feed" and the same word on screen, because to a
# reader it is one destination that means the nearest thing it can: the people
# you follow once there are any, this server while there are none.
PRIMARY_NAV_ITEMS: tuple[NavItem, ...] = (
    NavItem(
        # Films and series both live behind this entry, and have since the two
        # were folded into one page: naming it after half of what it holds sent
        # a reader looking for a section that does not exist.
        key="library",
        label=_("Library"),
        url_name="actor",
        icon="bi-collection-play",
        audience=MEMBERS,
        args=lambda request: [request.user.username],
    ),
    # No TV entry: a show is not a section of its own. It is found through the
    # one search and kept on the member's own page beside their films, which is
    # where the entry above already leads.
    NavItem(
        key="feed",
        label=_("Feed"),
        url_name="subscribed_timeline",
        icon="bi-broadcast",
        audience=MEMBERS,
        current_on=("local_timeline", "network_timeline"),
    ),
    NavItem(
        key="feed",
        label=_("Feed"),
        url_name="local_timeline",
        icon="bi-broadcast",
        audience=GUESTS,
    ),
    # Between the feed and the account, which is where the room for it was
    # kept. A guest has none and is offered none: there is no account for
    # anything to have happened to.
    NavItem(
        key=NOTIFICATIONS,
        label=_("Notifications"),
        url_name="notifications",
        icon="bi-bell",
        audience=MEMBERS,
        badge=_unread_notifications,
    ),
)


# What the launcher offers on a long press. The same destinations as the bar —
# a manifest is written once for everybody, so where the bar sends a reader to
# their own page by name, this sends them to the address that stands for it.
SHORTCUT_ITEMS: tuple[dict, ...] = (
    {
        "key": "library",
        "url_name": "my_movies",
        "name": _("My library"),
        "short_name": _("Library"),
    },
    {
        "key": "feed",
        "url_name": "subscribed_timeline",
        "name": _("What people are watching"),
        "short_name": _("Feed"),
    },
    {
        "key": NOTIFICATIONS,
        "url_name": "notifications",
        "name": _("What happened while you were away"),
        "short_name": _("Notifications"),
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
        # the page being read is theirs: on somebody else's library the entry
        # links away, and saying otherwise would make the bar lie about whose
        # page this is.
        current = url == request.path or current_url_name in item.current_on
        waiting = item.badge(request) if item.badge else 0
        resolved.append(
            {
                "key": item.key,
                "label": item.label,
                "icon": item.icon,
                "url": url,
                "current": current,
                # Whether the entry keeps a count at all, as against having
                # none waiting right now. The element is drawn either way and
                # hidden when it is empty: what refreshes it swaps it by its id,
                # and an element that is only in the page when the number is not
                # zero is one nothing can swap into.
                "badges": item.badge is not None,
                "badge": waiting,
                # Past a hundred the exact number stops being information and
                # starts being three digits in a circle the width of a thumb.
                "badge_label": "99+" if waiting > 99 else str(waiting),
            }
        )
    return resolved
