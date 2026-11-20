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
    # Which season of the series this row is about, when the source counts by
    # season rather than by title. A media server does, since it catalogues every
    # episode and knows exactly which season each sits in; a list-keeping site
    # does not, and leaves this empty. Said here rather than left to the ids,
    # because a season carries the series' numbers and its own place in it is the
    # one thing those numbers cannot say.
    season_number: int | None = None
    # Which episodes of that season were seen, when the source names them one by
    # one rather than counting them. A media server does — it catalogues every
    # episode and records what was played off each — and it is the only kind of
    # source that can, which is why the count beside this stays: read as a count,
    # three episodes are the first three of the season, and a member who watched
    # the last three would have three they never saw ticked off instead.
    episode_numbers: tuple[int, ...] = ()
    # Every viewing of a film, for a source that logs each one rather than the
    # title: the source's own reference for the viewing, and the day of it. What
    # lets a film seen three times be three viewings here, and reading the export
    # again land on the same three. Empty for a source that only says "seen".
    viewings: tuple[tuple[str, datetime.date | None], ...] = ()
    # The day each of ``episode_numbers`` was first seen, for a source that dates
    # episodes one by one. Without it every episode of the season takes
    # ``watched_date``, and a series watched over three years lands on one day.
    episode_days: tuple[tuple[int, datetime.date | None], ...] = ()
    # Grades given to single episodes of the season, out of five.
    episode_ratings: tuple[tuple[int, float], ...] = ()
    spoiler: bool = False
    # The member's own lists the title is on: the list's reference among the
    # source's :class:`ListDraft`, the title's place on it, and its note there.
    lists: tuple[tuple[str, int, str], ...] = ()

    @property
    def is_movie(self) -> bool:
        return self.kind == MOVIE


@dataclass(frozen=True)
class ListDraft:
    """One of the member's own lists, as the source names it, without its titles.

    The titles are on the entries, which find their way into this catalogue one
    by one; the list itself is only made once they have. ``skipped`` counts what
    the list held that a list here cannot: a season, an episode, a person.
    """

    ref: str
    title: str
    description: str = ""
    visibility: str = ""
    skipped: int = 0


@dataclass(frozen=True)
class Extras:
    """What a file says beside its titles: the member's own lists, and whether it is whole.

    ``partial`` is the source's own word that it could not write everything out,
    which only it can know and which the member should hear before trusting it.
    """

    lists: list[ListDraft] = field(default_factory=list)
    partial: bool = False
    # What the file held that has nowhere to go here, counted by kind, so the
    # member is told rather than left to look for it.
    left_out: dict[str, int] = field(default_factory=dict)


@dataclass(frozen=True)
class Part:
    """One kind of file an export comes in, for a service that hands out several.

    Asked for in a field of its own because the files cannot always tell what
    they are: two of them may share a header, and their names are whatever the
    member's browser saved them as.
    """

    key: str
    label: str
    # Whether the member may choose several files of this kind at once.
    many: bool = False


@dataclass(frozen=True)
class Source:
    """One export this server knows how to read."""

    key: str
    label: str
    # The path to the export on the other service's own site, in the member's
    # words rather than ours: an import fails most often at the download.
    hint: str
    # What the file picker offers. Not a check — the readers sniff what they are
    # handed — only a way to save the member from choosing an obvious wrong file.
    accepts: str
    read: object
    # Reads what the same file says beside its titles, for a source that says more.
    read_extras: object = None
    # The service a member knows this file from, which is the page it is offered
    # on. Several sources can share one: a media server read live and read from a
    # file is still one service to the member.
    service: str = ""
    # Where the other service hands the export out, opened from the first step.
    export_url: str = ""
    # What draws this way in on the service's page. A file by default; a source
    # reached by signing in somewhere draws its own.
    road_template: str = "imports/components/roads/file.html"
    # How the review page words what the file held and this server has nowhere to
    # put: for each kind the source counts in :attr:`Extras.left_out`, a function of
    # the count returning the line.
    left_out_words: dict = field(default_factory=dict)
    # The kinds of file a source sent in several asks for, each in its own field.
    # Its reader is then handed a mapping of each part's key to the files chosen
    # for it, rather than one file.
    parts: tuple[Part, ...] = ()

    @property
    def service_key(self) -> str:
        return self.service or self.key

    def entries(self, fileobj) -> list[Entry] | None:
        """Return what the file holds, or ``None`` if it is not this source's.

        ``fileobj`` is the uploaded file, or for a source sent in parts, the files
        of each part by its key.
        """
        return self.read(fileobj)

    def left_out_lines(self, left_out: dict) -> list[str]:
        """Return the review page's lines for what an import of this source left out."""
        return [
            str(self.left_out_words[kind](count))
            for kind, count in (left_out or {}).items()
            if kind in self.left_out_words and count
        ]

    def extras(self, fileobj) -> Extras:
        """Return the lists the file holds and whether it is whole, if the source says."""
        return self.read_extras(fileobj) if self.read_extras is not None else Extras()


def _letterboxd() -> Source:
    from .letterboxd import read

    return Source(
        key="letterboxd",
        label=_("Letterboxd"),
        hint=_("Settings → Data → Export your data"),
        export_url="https://letterboxd.com/settings/data/",
        accepts=".zip",
        read=read,
    )


def _myanimelist() -> Source:
    from .myanimelist import read

    return Source(
        key="mal",
        label=_("MyAnimeList"),
        hint=_("Profile → Export → Anime list"),
        export_url="https://myanimelist.net/panel.php?go=export",
        accepts=".xml,.gz",
        read=read,
    )


def _jellyfin() -> Source:
    from .jellyfin import read

    return Source(
        key="jellyfin",
        label=_("Jellyfin"),
        # Jellyfin has no export: the file is what its own API answers, which
        # only the road's template can say how to ask for.
        hint="",
        accepts=".json",
        read=read,
        road_template="imports/components/roads/jellyfin_file.html",
    )


# Built on demand so that importing this module — which the models do, for the
# field's choices — does not drag in every reader on the way.
_BUILDERS = {"letterboxd": _letterboxd, "mal": _myanimelist, "jellyfin": _jellyfin}

# Both the picker and the pipeline read this list. Two lists that happened to
# agree is how a source ends up offered and unreadable.
SOURCE_CHOICES = [
    ("letterboxd", _("Letterboxd")),
    ("mal", _("MyAnimeList")),
    ("jellyfin", _("Jellyfin")),
]


def source(key: str) -> Source | None:
    """Return the source ``key`` names, or ``None`` if nothing answers to it."""
    builder = _BUILDERS.get(key)
    return builder() if builder is not None else None


def sources() -> list[Source]:
    """Return every source, in the order the picker offers them."""
    return [_BUILDERS[key]() for key, _label in SOURCE_CHOICES]


def sources_of(service: str) -> list[Source]:
    """Return the sources a member reaches from ``service``'s page, in picker order."""
    return [found for found in sources() if found.service_key == service]


def a_lone_episode(entry) -> bool:
    """Whether an entry, or the row it was filed as, is one episode nobody placed.

    A source that names a single episode by its own number alone — IMDb does —
    cannot say which season it is in, nor where; the matcher places it, and its
    place lands wholly in the offset. Such an entry numbers its one episode 0,
    so that an offset, which cannot be negative, reaches every episode, a
    season's episode 0 included.
    """
    return not entry.is_movie and entry.season_number is None and len(entry.episode_numbers) == 1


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
    "a_lone_episode",
    "DROPPED",
    "MOVIE",
    "SOURCE_CHOICES",
    "TV",
    "WATCHED",
    "WATCHING",
    "WATCHLIST",
    "Entry",
    "Extras",
    "ListDraft",
    "Part",
    "Source",
    "parse_date",
    "source",
    "sources",
]
