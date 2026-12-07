"""What kinds of media server this one knows how to be connected to.

Forms and connectors stay out of this table: ``models`` imports it at startup.
"""

from __future__ import annotations

from dataclasses import dataclass

from django.utils.translation import gettext_lazy as _

from connectors.plugin_payload import Watch
from connectors.plugin_payload import read as read_payload
from moviebuff.viewings import SOURCE_JELLYFIN, SOURCE_PLEX

JELLYFIN = "jellyfin"
PLEX = "plex"


@dataclass(frozen=True)
class Switch:
    """One thing a member lets their own server write to their account here.

    ``field`` is the model column; the switches form builds from these, so a POST cannot set others.
    """

    field: str
    # Lazily translated: imported at startup, before any language is chosen.
    label: str
    help_text: str = ""


@dataclass(frozen=True)
class Service:
    """One kind of media server, as the Connections panel needs it described.

    ``history_templates`` are the ways to ask for past history, first one offered.
    """

    key: str
    # The brand, never translated: a member matches it against the software they run.
    name: str
    switches: tuple[Switch, ...] = ()
    card_template: str = ""
    history_templates: tuple[str, ...] = ()
    # In place of the disconnect button, for a kind disconnected somewhere else as well.
    footer_template: str = ""
    # What a viewing it writes is filed under, one of :data:`moviebuff.viewings.SOURCE_CHOICES`.
    source: str = ""
    # Opening a title on the member's server needs our plugin there.
    opens_titles: bool = False


JELLYFIN_SERVICE = Service(
    key=JELLYFIN,
    name="Jellyfin",
    source=SOURCE_JELLYFIN,
    opens_titles=True,
    card_template="connections/components/cards/jellyfin.html",
    history_templates=(
        "connections/components/history/jellyfin_code.html",
        "connections/components/history/jellyfin_key.html",
    ),
    # A help text appears only where a member would otherwise get it wrong: one of these four cannot
    # work live.
    switches=(
        Switch("record_plays", _("What I watch to the end")),
        Switch("record_marks", _("What I mark watched or unwatched there")),
        Switch("record_ratings", _("The ratings I give there")),
        Switch(
            "record_favourites",
            _("What I star there"),
            _("imports only, for the moment"),
        ),
    ),
)

PLEX_SERVICE = Service(
    key=PLEX,
    name="Plex",
    source=SOURCE_PLEX,
    card_template="connections/components/cards/plex.html",
    footer_template="connections/components/cards/plex_footer.html",
    # Plex sends no webhook for a title marked watched by hand (seen in Plex Web on 2026-11-11).
    switches=(
        Switch("record_plays", _("What I watch to the end"), _("logged at nine tenths played")),
        Switch(
            "record_ratings",
            _("The ratings I give there"),
            _("out of ten there, out of five here"),
        ),
    ),
)

# Keyed by the ``service`` column, ordered: the panel offers unconnected kinds in this order.
KNOWN = {JELLYFIN_SERVICE.key: JELLYFIN_SERVICE, PLEX_SERVICE.key: PLEX_SERVICE}

# Derived from the table, never written twice: two lists that disagree leave a service undrawable.
SERVICE_CHOICES = [(service.key, service.name) for service in KNOWN.values()]


def service_named(key: str) -> Service:
    """Return the service ``key`` names, or a stand-in that still draws.

    Never ``None``: a row of a dropped kind is still the member's and would break the tab.
    """
    known = KNOWN.get(key)
    if known is not None:
        return known
    return Service(key=key, name=key or _("Unknown"), source=key)


def source_of(connection) -> str:
    """Return what the viewings ``connection`` writes are filed under."""
    return service_named(connection.service).source


def said_in(event) -> Watch | None:
    """Read a stored event as the service that sent it means it."""
    return read_payload(event.body, likes=event.connection.service != PLEX)
