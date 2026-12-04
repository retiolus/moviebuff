"""What a calendar holds: the kinds of release and the shelves it reads, saved or asked for."""

from __future__ import annotations

from django.utils.translation import gettext_lazy as _
from django.utils.translation import pgettext_lazy

from moviebuff.shelves import WATCHED, WATCHING, WATCHLIST
from movies.models import MovieRelease

# The four kinds of arrival and their glyph; the glyph also tells a film from an episode.
BROADCAST = "broadcast"
RELEASE_KINDS = {
    MovieRelease.CINEMA: ("ticket-perforated", _("In cinemas")),
    MovieRelease.DIGITAL: ("cloud-arrow-down", _("Streaming")),
    MovieRelease.PHYSICAL: ("disc", _("On disc")),
    BROADCAST: ("broadcast", _("On air")),
}
FILM_RELEASES = (MovieRelease.CINEMA, MovieRelease.DIGITAL, MovieRelease.PHYSICAL)

# A title's standing as one word, on the entry because a pill's hover text has no badge; same msgids
# as the badge.
SHELF_WORDS = {
    WATCHING: pgettext_lazy("activity badge", "Watching"),
    WATCHLIST: pgettext_lazy("activity badge", "Watchlist"),
    WATCHED: pgettext_lazy("activity badge", "Watched"),
}

DEFAULT_RELEASES = tuple(RELEASE_KINDS)
DEFAULT_SHELVES = (WATCHING, WATCHLIST)

# Field names, in the calendar's address and in Settings; ``picked`` says the address chooses.
RELEASE_FIELD = "release"
SHELF_FIELD = "shelf"
PICKED = "picked"


def _kept(values, offered) -> tuple[str, ...]:
    """``values`` that are offered, in the offered order."""
    named = set(values) if isinstance(values, list | tuple) else set()
    return tuple(value for value in offered if value in named)


def saved_choices(profile) -> tuple[tuple[str, ...], tuple[str, ...]]:
    """The releases and shelves ``profile`` saved, or the defaults while nothing is saved."""
    kept = getattr(profile, "calendar_choices", None)
    if not isinstance(kept, dict):
        return DEFAULT_RELEASES, DEFAULT_SHELVES
    return _kept(kept.get("releases"), RELEASE_KINDS), _kept(kept.get("shelves"), SHELF_WORDS)


def asked_choices(data) -> tuple[tuple[str, ...], tuple[str, ...]]:
    """The releases and shelves a form or an address ticks; anything else is dropped."""
    return (
        _kept(data.getlist(RELEASE_FIELD), RELEASE_KINDS),
        _kept(data.getlist(SHELF_FIELD), SHELF_WORDS),
    )


def stored(releases, shelves) -> dict:
    return {"releases": list(releases), "shelves": list(shelves)}


# A phone fits four releases across only as a glyph above one short word.
SHORT_RELEASE_NAMES = {
    MovieRelease.CINEMA: pgettext_lazy("calendar release, short", "Cinema"),
    MovieRelease.DIGITAL: pgettext_lazy("calendar release, short", "Online"),
    MovieRelease.PHYSICAL: pgettext_lazy("calendar release, short", "Disc"),
    BROADCAST: pgettext_lazy("calendar release, short", "Episodes"),
}


def _release_name(kind):
    return _("Episodes") if kind == BROADCAST else RELEASE_KINDS[kind][1]


def choice_rows(releases, shelves) -> dict:
    """Every choice with its glyph, its name and whether it is ticked, for a form to draw."""
    return {
        "releases_label": _("Releases"),
        "shelves_label": pgettext_lazy("calendar shelves", "From"),
        "releases": [
            {
                "value": kind,
                "icon": icon,
                "label": _release_name(kind),
                "short": SHORT_RELEASE_NAMES[kind],
                "on": kind in releases,
            }
            for kind, (icon, _note) in RELEASE_KINDS.items()
        ],
        "shelves": [
            {"value": shelf, "icon": "", "label": word, "short": "", "on": shelf in shelves}
            for shelf, word in SHELF_WORDS.items()
        ],
    }


def summary(releases, shelves, saved) -> list:
    """What differs from the saved choices, named for the folded Filter button."""
    saved_releases, saved_shelves = saved
    named = [_release_name(kind) for kind in releases] if releases != saved_releases else []
    if shelves != saved_shelves:
        named += [SHELF_WORDS[shelf] for shelf in shelves]
    return named
