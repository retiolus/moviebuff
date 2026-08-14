"""The one shape every export is read into, and the list of the sources read.

An import has two halves that must not know each other. One knows a format —
Letterboxd's zip of CSVs, MyAnimeList's XML — and nothing about this catalogue.
The other matches titles, writes shelves and viewings, and knows nothing about
where they came from. :class:`Entry` is the seam: a source produces them, and
everything downstream reads only these.

Adding a source is therefore adding one module here and one line to
:data:`SOURCES`. Nothing in the matching, the review page or the writes changes,
which is the whole point of the seam.
"""

from __future__ import annotations

import datetime
from dataclasses import dataclass, field

from django.utils.translation import gettext_lazy as _

from moviebuff.catalogues import MOVIE, TV

# The standings an entry can carry, spelled the way this project spells them —
# ``TvShelf``'s words, which a film reads too. Empty means the source said
# nothing this project has a shelf for, and the member's own standing is left be.
WATCHLIST = "watchlist"
WATCHING = "watching"
WATCHED = "watched"
DROPPED = "dropped"


@dataclass(frozen=True)
class Entry:
    """One title an export names, with everything the member recorded about it.

    ``ids`` holds the catalogue numbers the source knows — ``{"mal": "41457"}``
    from an anime list, nothing at all from Letterboxd, whose export carries no
    identifier a third party can read. Whatever it holds, matching starts there
    and falls back to the title, never the other way round.

    ``rating`` is already on this project's scale of five, because converting it
    is the source's job: only the source knows what its own numbers meant.
    """

    source_ref: str
    kind: str
    title: str
    year: int | None = None
    ids: dict = field(default_factory=dict)
    shelf: str = ""
    rating: float | None = None
    review: str = ""
    watched_date: datetime.date | None = None
    rewatch: bool = False
    # How much of a series was seen. Both zero for a film, and for a series the
    # source numbered without saying how long it runs.
    episodes_watched: int = 0
    episodes_total: int = 0

    @property
    def is_movie(self) -> bool:
        return self.kind == MOVIE


@dataclass(frozen=True)
class Source:
    """One export this server knows how to read."""

    key: str
    label: str
    # What the member is looking for on the other service's own site, said in
    # their words rather than ours: an import fails most often at the download.
    hint: str
    # What the file picker offers. Not a check — the readers sniff what they are
    # handed — only a way to save the member from choosing an obvious wrong file.
    accepts: str
    read: object

    def entries(self, fileobj) -> list[Entry] | None:
        """Return what the file holds, or ``None`` if it is not this source's."""
        return self.read(fileobj)


def _letterboxd() -> Source:
    from .letterboxd import read

    return Source(
        key="letterboxd",
        label=_("Letterboxd"),
        hint=_(
            "On Letterboxd, open Settings → Data → Export your data. Upload the "
            "ZIP file it downloads, without unpacking it."
        ),
        accepts=".zip",
        read=read,
    )


def _myanimelist() -> Source:
    from .myanimelist import read

    return Source(
        key="mal",
        label=_("MyAnimeList"),
        hint=_(
            "On MyAnimeList, open your profile → Export, choose the anime list, "
            "and upload the file it downloads."
        ),
        accepts=".xml,.gz",
        read=read,
    )


# Built on demand so that importing this module — which the models do, for the
# field's choices — does not drag in every reader on the way.
_BUILDERS = {"letterboxd": _letterboxd, "mal": _myanimelist}

# Both the picker and the pipeline read this list. Two lists that happened to
# agree is how a source ends up offered and unreadable.
SOURCE_CHOICES = [
    ("letterboxd", _("Letterboxd")),
    ("mal", _("MyAnimeList")),
]


def source(key: str) -> Source | None:
    """Return the source ``key`` names, or ``None`` if nothing answers to it."""
    builder = _BUILDERS.get(key)
    return builder() if builder is not None else None


def sources() -> list[Source]:
    """Return every source, in the order the picker offers them."""
    return [_BUILDERS[key]() for key, _label in SOURCE_CHOICES]


def parse_date(value: str) -> datetime.date | None:
    """Read a plain ``YYYY-MM-DD`` day, returning ``None`` for anything else.

    Shared because both formats write their dates this way and both have rows
    where the cell is empty, malformed, or a placeholder standing in for "never
    said" — none of which is a date, and none of which is worth failing on.
    """
    try:
        return datetime.date.fromisoformat((value or "").strip()[:10])
    except ValueError:
        return None


__all__ = [
    "DROPPED",
    "MOVIE",
    "SOURCE_CHOICES",
    "TV",
    "WATCHED",
    "WATCHING",
    "WATCHLIST",
    "Entry",
    "Source",
    "parse_date",
    "source",
    "sources",
]
