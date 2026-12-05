"""What a service's page and the Connections tab read about a member's connections.

Two pages draw them: a tile per kind on the tab, and the whole connection on the service's page.
"""

from __future__ import annotations

from urllib.parse import urlsplit

from django.utils import formats, timezone
from django.utils.translation import gettext as _
from django.utils.translation import ngettext

from moviebuff import plugin_release
from moviebuff.service_tiles import Tile

from . import known_services, plex, selectors, unplaced
from .forms import BrowseAddressForm, pair_form_for, pull_form_for
from .known_services import PLEX

# Five rows answer "is any of this working"; fifty make a log.
EVENTS_SHOWN = 5


def is_linked(connection) -> bool:
    """Whether the member's server has ever spoken for this connection.

    A binding names the account; a hand-pasted hook names nobody until its first event.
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

    Plus one for a kind since removed from the register: its page is the only way to be rid of it.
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

    Ids are one namespace per document: a duplicate puts the cursor in somebody else's field.
    """
    return f"id_{road}{service_key}_%s"


def row(user, service, *, pull_form=None, pair_form=None, browse_form=None) -> dict:
    """Everything a service's page draws about the member's connection to ``service``.

    ``connection`` is ``None`` until the first gesture makes one, and for a visitor (``user`` is
    ``None``); the forms still draw.
    """
    connection = (
        user.server_connections.filter(service=service.key).first() if user is not None else None
    )
    if pull_form is None:
        pull_form = pull_form_for(service, auto_id=form_ids(service.key))
    if pair_form is None:
        pair_form = pair_form_for(service, auto_id=form_ids(service.key, "pair_"))
    if browse_form is None and service.opens_titles:
        browse_form = BrowseAddressForm(
            initial={"browse_url": connection.browse_url if connection else ""},
            auto_id=form_ids(service.key, "browse_"),
        )
    linked = connection is not None and is_linked(connection)
    return {
        "connection": connection,
        "service": service,
        "linked": linked,
        # A member with two Jellyfins tells them apart by name, never by account.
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
        # A plugin build artefact may be absent; a repository address answering 404 sends an
        # administrator hunting.
        "plugin_published": plugin_release.published(),
        # Who this server signs in to Plex as, for the browser to open the PIN under.
        "plex_client": plex.client_id_for(user) if service.key == PLEX and user else "",
    }
