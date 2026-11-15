"""What a service's page and the Connections tab read about a member's connections.

Built here rather than in the views because two pages draw them and neither owns
the other: the Connections tab draws a tile per kind of server, and a service's
own page draws the whole of one connection — or the way to make one, which is the
same row with no connection in it yet.
"""

from __future__ import annotations

from urllib.parse import urlsplit

from django.utils import formats, timezone
from django.utils.translation import gettext as _
from django.utils.translation import ngettext

from moviebuff import plugin_release
from moviebuff.service_tiles import Tile

from . import known_services, selectors, unplaced
from .forms import BrowseAddressForm, pair_form_for, pull_form_for

# How much of one connection's history the page shows. What this list answers is
# "is any of this working at all", which five rows answer and fifty make a log of.
EVENTS_SHOWN = 5


def is_linked(connection) -> bool:
    """Whether the member's server has ever spoken for this connection.

    A binding names the account on the far side; a hook pasted by hand names
    nobody until its first event. Either is a server that is talking to this one.
    """
    return bool(connection.remote_user_name or connection.last_event_at)


def host_of(connection) -> str:
    """Return the name of the member's server, as their own browser reaches it, or ``""``."""
    try:
        return urlsplit(connection.browse_url).hostname or ""
    except ValueError:
        return ""


def tiles(user) -> list[Tile]:
    """Return one tile per kind of server this one can be connected to.

    And one for a connection whose kind was since taken out of the register: it is
    still the member's, their server may still be calling it, and its page is the
    only way left to be rid of it.
    """
    held = {connection.service: connection for connection in selectors.connections_of(user)}
    kinds = [*known_services.KNOWN, *(key for key in held if key not in known_services.KNOWN)]
    return [_tile(known_services.service_named(key), held.get(key)) for key in kinds]


def _tile(service, connection) -> Tile:
    if connection is None or not is_linked(connection):
        return Tile(key=service.key, name=service.name)
    waiting = unplaced.titles_waiting(connection)
    if waiting:
        line = ngettext("%(count)d title to sort", "%(count)d titles to sort", waiting) % {
            "count": waiting
        }
    elif host_of(connection):
        line = host_of(connection)
    elif connection.last_event_at:
        line = _("Last heard from %(when)s") % {"when": _day(connection.last_event_at)}
    else:
        line = ""
    return Tile(key=service.key, name=service.name, line=line, linked=True, waiting=waiting)


def _day(moment) -> str:
    return formats.date_format(timezone.localtime(moment), "DATE_FORMAT")


def form_ids(service_key: str, road: str = "") -> str:
    """The pattern one form's fields are given ids from.

    A service's page draws several forms that ask for the same thing — the code
    road and the key road both begin with the address — and the ids are one
    namespace for the whole document. A duplicate is a label that puts the cursor
    in somebody else's field.
    """
    return f"id_{road}{service_key}_%s"


def row(user, service, *, pull_form=None, pair_form=None, browse_form=None) -> dict:
    """Everything a service's page draws about the member's connection to ``service``.

    ``connection`` is ``None`` until the member's first gesture makes one, and
    every form here still draws: the first gesture is what makes it.
    """
    connection = user.server_connections.filter(service=service.key).first()
    if pull_form is None:
        pull_form = pull_form_for(service, auto_id=form_ids(service.key))
    if pair_form is None:
        pair_form = pair_form_for(service, auto_id=form_ids(service.key, "pair_"))
    if browse_form is None:
        browse_form = BrowseAddressForm(
            initial={"browse_url": connection.browse_url if connection else ""},
            auto_id=form_ids(service.key, "browse_"),
        )
    linked = connection is not None and is_linked(connection)
    return {
        "connection": connection,
        "service": service,
        "linked": linked,
        # Which server this is, beside which account on it: a member with two
        # Jellyfins tells them apart by name, never by account.
        "host": host_of(connection) if connection else "",
        "switches": [
            {
                "field": switch.field,
                "label": switch.label,
                "help_text": switch.help_text,
                "on": getattr(connection, switch.field, False) if connection else True,
            }
            for switch in service.switches
        ],
        "pull_form": pull_form,
        "pair_form": pair_form,
        "browse_form": browse_form,
        "waiting": unplaced.titles_waiting(connection) if connection else 0,
        "links": unplaced.link_rows(connection) if connection else [],
        "recent_events": (
            selectors.recent_events(connection, limit=EVENTS_SHOWN) if connection else []
        ),
        # The plugin is a build artefact a server may not hold, and a repository
        # address that answers 404 sends an administrator hunting on their side.
        "plugin_published": plugin_release.published(),
    }
