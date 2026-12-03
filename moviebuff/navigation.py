"""The one list the site navigates by: the top bar and the installed app's long-press menu."""

from collections.abc import Callable
from dataclasses import dataclass, field
from typing import Any

from django.urls import reverse
from django.utils.translation import gettext_lazy as _

# Who an entry is drawn for: a bar that hides what a stranger may read hides the site's offer.
EVERYONE = "everyone"
MEMBERS = "members"
GUESTS = "guests"

# The one entry that carries a count; the refreshing answer must build the same element ids as the
# bar.
NOTIFICATIONS = "notifications"


@dataclass(frozen=True)
class NavItem:
    key: str
    label: Any
    url_name: str
    icon: str = ""
    audience: str = EVERYONE
    # Pages the entry stands on beyond its link; kept narrow so an entry never claims a page it
    # cannot return to.
    current_on: tuple[str, ...] = ()
    # Only for an address that differs per reader: returns the arguments to reverse the route with.
    args: Callable[[Any], list] | None = field(default=None, repr=False)
    # What is waiting behind the entry, if anything: called with the request, returns a number.
    badge: Callable[[Any], int] | None = field(default=None, repr=False)

    def is_for(self, user) -> bool:
        if self.audience == MEMBERS:
            return user.is_authenticated
        if self.audience == GUESTS:
            return not user.is_authenticated
        return True


def _unread_notifications(request) -> int:
    """How many piles of notifications the reader has not been through.

    Imported where called: the navigation must not import the notifications app at module import.
    """
    from notifications.selectors import unread_count

    return unread_count(request.user)


# Two entries share the key "feed" and one word: the people you follow once there are any, else this
# server.
PRIMARY_NAV_ITEMS: tuple[NavItem, ...] = (
    NavItem(
        # Films and series both live behind this entry.
        key="library",
        label=_("Library"),
        url_name="actor",
        icon="bi-collection-play",
        audience=MEMBERS,
        args=lambda request: [request.user.username],
    ),
    NavItem(
        key="up_next",
        label=_("Up next"),
        url_name="up_next",
        icon="bi-play-circle",
        audience=MEMBERS,
    ),
    # No TV entry: a show is found through the one search and on the member's own page.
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
    # A guest is offered none: there is no account for anything to have happened to.
    NavItem(
        key=NOTIFICATIONS,
        label=_("Notifications"),
        url_name="notifications",
        icon="bi-bell",
        audience=MEMBERS,
        badge=_unread_notifications,
    ),
)


# The launcher's long press: a manifest is written once for everybody, so it uses the address
# standing for the reader's own page.
SHORTCUT_ITEMS: tuple[dict, ...] = (
    {
        "key": "library",
        "url_name": "my_movies",
        "name": _("My library"),
        "short_name": _("Library"),
    },
    {
        "key": "up_next",
        "url_name": "up_next",
        "name": _("What to watch next"),
        "short_name": _("Up next"),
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
    resolved = []
    current_url_name = getattr(request.resolver_match, "url_name", None)
    for item in PRIMARY_NAV_ITEMS:
        if not item.is_for(request.user):
            continue
        url = reverse(item.url_name, args=item.args(request) if item.args else None)
        # An entry that links to the reader's own page is current only on their page, not on
        # somebody else's library.
        current = url == request.path or current_url_name in item.current_on
        waiting = item.badge(request) if item.badge else 0
        resolved.append(
            {
                "key": item.key,
                "label": item.label,
                "icon": item.icon,
                "url": url,
                "current": current,
                # Drawn even with none waiting and hidden when empty: the refresh swaps it by id,
                # and an absent element cannot be swapped into.
                "badges": item.badge is not None,
                "badge": waiting,
                # Past a hundred the exact number is three digits in a thumb-wide circle.
                "badge_label": "99+" if waiting > 99 else str(waiting),
            }
        )
    return resolved
