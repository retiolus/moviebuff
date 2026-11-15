"""What kinds of media server this one knows how to be connected to.

One entry today and a table anyway, because the difference between a panel with
a Jellyfin section in it and a panel with a section per connected server is not
a matter of how many there are — it is where the Jellyfin-shaped sentences live.
Written into the page, they have to be found and prised apart the day a second
kind arrives, and the ones easiest to miss are the worst of them: a switch whose
help text describes a blind spot in one particular plugin, a paragraph telling a
member to open a dashboard that another server does not have.

So the page reads this instead. A service is a name a member recognises, the
steps for linking it and for bringing its history across kept as templates of
their own, and the list of what it may be allowed to write here. Adding the
next kind is an entry here, a template beside it, a reader under ``connectors``
and a form in :mod:`connections.forms` — and nothing at all in the panel, which
is the point.

What is deliberately not here is anything the page does not draw. Which form
asks a member where their server is belongs to :mod:`connections.forms`, which
owns form classes; which connector dials it belongs to
:mod:`connections.services`, which owns the dialling. A registry that gathered
all three would become the single place every future service has to be threaded
through, which is the thing this exists to avoid — and it would drag form
classes and HTTP code into an import that ``models`` performs at startup.
"""

from __future__ import annotations

from dataclasses import dataclass

from django.utils.translation import gettext_lazy as _

from moviebuff.viewings import SOURCE_JELLYFIN

JELLYFIN = "jellyfin"


@dataclass(frozen=True)
class Switch:
    """One thing a member lets their own server write to their account here.

    A list per service rather than a fixed set of four, because what a server can
    be asked about is the server's business. Jellyfin can say a title was played
    and can say it was rated; something that only ever announces a finished
    episode has no rating switch to offer, and drawing one that quietly governs
    nothing is worse than drawing none.

    ``field`` is the column on :class:`connections.models.MediaServerConnection`
    the switch stands for, and naming it here is also what keeps the form honest:
    :class:`connections.forms.SwitchesForm` builds itself from these, so a column
    added to that model later is a line somebody writes here on purpose, never
    something a POST silently gains the power to set.
    """

    field: str
    # Both lazily translated: this module is imported at startup, long before a
    # request has said which language it wants to be read in.
    label: str
    help_text: str = ""


@dataclass(frozen=True)
class Service:
    """One kind of media server, as the Connections panel needs it described.

    ``card_template`` is how this kind of server is linked, drawn on its page
    until it has been: a server that runs a plugin of ours is bound with a code;
    one a member authorises by being sent to it and sent back needs a button
    instead. Everything every kind shares — the switches, what is waiting, what
    arrived lately — is drawn around it once it is linked.

    ``history_templates`` are the ways this server can be asked, once, for what
    the member watched before linking it, first one first. The page offers the
    first and folds the rest, followed by any file the import sources read for
    the same service.
    """

    key: str
    # The brand, never translated and never localised: a member matches this
    # against what is written on the software they are running.
    name: str
    switches: tuple[Switch, ...] = ()
    card_template: str = ""
    history_templates: tuple[str, ...] = ()
    # What a viewing it writes is filed under, one of :data:`moviebuff.viewings.SOURCE_CHOICES`.
    source: str = ""


JELLYFIN_SERVICE = Service(
    key=JELLYFIN,
    name="Jellyfin",
    source=SOURCE_JELLYFIN,
    card_template="connections/components/cards/jellyfin.html",
    history_templates=(
        "connections/components/history/jellyfin_code.html",
        "connections/components/history/jellyfin_key.html",
    ),
    # Each help text earns its line or is not there. What a switch does is in its
    # label; what is written beside it is only what a member would otherwise get
    # wrong — that one of these four cannot work live however it is set.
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

# Keyed by what the ``service`` column holds, and ordered: the panel offers what
# is not yet connected in this order, so it is the order a member reads them in.
KNOWN = {JELLYFIN_SERVICE.key: JELLYFIN_SERVICE}

# What the model offers as choices, derived rather than written twice. Two lists
# that happen to agree are how a service ends up connectable and undrawable.
SERVICE_CHOICES = [(service.key, service.name) for service in KNOWN.values()]


def service_named(key: str) -> Service:
    """Return the service ``key`` names, or a stand-in that still draws.

    Never ``None``, and that is the whole of why this is a function. A row whose
    kind this code no longer knows — one dropped between one deploy and the next
    — is still a member's connection, with a secret their server is calling and
    entries it wrote to their account. Handing the panel nothing for it would take
    the whole settings tab down, and handing it a blank would draw a card with no
    name on it. So an unknown key comes back as itself: no steps, no switches,
    and the two buttons that let a member be rid of it.
    """
    known = KNOWN.get(key)
    if known is not None:
        return known
    return Service(key=key, name=key or _("Unknown"), source=key)


def source_of(connection) -> str:
    """Return what the viewings ``connection`` writes are filed under."""
    return service_named(connection.service).source
