"""The one shape every export is read into (:class:`Entry`) and the list of sources.

A new source is one module and one line in :data:`SOURCES`.
"""

from __future__ import annotations

import datetime
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import dataclass, field

from django.utils.translation import gettext_lazy as _

from connectors.archives import Encrypted, TooLarge
from moviebuff.catalogues import MOVIE, TV

# The standings an entry carries, in ``TvShelf``'s words (films read them too); empty leaves the
# member's own standing alone.
WATCHLIST = "watchlist"
WATCHING = "watching"
WATCHED = "watched"
DROPPED = "dropped"


@dataclass(frozen=True)
class Entry:
    """One title an export names, with everything the member recorded about it.

    ``ids`` are the source's catalogue numbers (``{"mal": "41457"}``); ``rating`` is out of five.
    """

    source_ref: str
    kind: str
    title: str
    year: int | None = None
    ids: dict = field(default_factory=dict)
    # The title's page on the source's site, for the member to check what the export meant.
    link: str = ""
    # The day the source says the member recorded the title, for a record naming no day seen.
    recorded_on: datetime.date | None = None
    shelf: str = ""
    rating: float | None = None
    review: str = ""
    watched_date: datetime.date | None = None
    rewatch: bool = False
    # How much of a series was seen: both zero for a film or a series of unknown length.
    episodes_watched: int = 0
    episodes_total: int = 0
    # Which season the row is about, for a source counting by season (a media server): a season
    # carries the series' numbers, which cannot say it.
    season_number: int | None = None
    # Which episodes were seen when named one by one (media servers only). The count stays: read
    # alone, three episodes are the first three.
    episode_numbers: tuple[int, ...] = ()
    # Every viewing of a film as the source's reference and day, so a film seen three times is
    # three viewings and a re-import lands on the same. Empty for a source that only says "seen".
    viewings: tuple[tuple[str, datetime.date | None], ...] = ()
    # The day each of ``episode_numbers`` was first seen; without it every episode takes
    # ``watched_date``.
    episode_days: tuple[tuple[int, datetime.date | None], ...] = ()
    # Grades given to single episodes of the season, out of five.
    episode_ratings: tuple[tuple[int, float], ...] = ()
    spoiler: bool = False
    # One episode named by its own number alone (IMDb); a missing season can also mean a cour.
    # The matcher places it by offset; its episode is numbered 0 so the offset reaches episode 0.
    lone_episode: bool = False
    # A season the source says was watched through: every episode of it, the named days kept.
    whole: bool = False
    # The language the review is in, when the source says.
    language: str = ""
    # The member's own lists the title is on: the list's reference among :class:`ListDraft`, its
    # place, its note.
    lists: tuple[tuple[str, int, str], ...] = ()

    @property
    def is_movie(self) -> bool:
        return self.kind == MOVIE


@dataclass(frozen=True)
class ListDraft:
    """One of the member's own lists as the source names it, without its titles.

    ``skipped`` counts what a list here cannot hold: a season, an episode, a person.
    """

    ref: str
    title: str
    description: str = ""
    visibility: str = ""
    skipped: int = 0


@dataclass(frozen=True)
class Extras:
    """What a file says beside its titles: the member's own lists, and whether it is whole.

    ``partial`` is the source's word that it could not write everything out.
    """

    lists: list[ListDraft] = field(default_factory=list)
    partial: bool = False
    # What the file held that has nowhere to go here, counted by kind, so the member is told.
    left_out: dict[str, int] = field(default_factory=dict)


class Refused(Exception):
    """The file is the source's but cannot be read as it stands; the message says what to do."""


ENCRYPTED = _(
    "This archive is locked with a password. Unzip it, compress the folder again without one and "
    "choose that file."
)
TOO_LARGE = _("This archive is too large to be read here.")


@contextmanager
def refusing_archives() -> Iterator[None]:
    """Turn an archive a connector will not unpack into a :class:`Refused` saying why."""
    try:
        yield
    except Encrypted as err:
        raise Refused(str(ENCRYPTED)) from err
    except TooLarge as err:
        raise Refused(str(TOO_LARGE)) from err


@dataclass(frozen=True)
class Part:
    """One kind of file in an export a service hands out in several, asked in its own field.

    Files may share a header and their names are whatever the browser saved.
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
    # The path to the export on the other service's site, in the member's words: downloads are
    # where imports fail.
    hint: str
    # What the file picker offers: no check (readers sniff), only a guard against an obvious wrong
    # file.
    accepts: str
    read: object
    # Reads what the file says beside its titles, for a source that says more.
    read_extras: object = None
    # The service the member knows the file from; sources share one (a media server read live or
    # from a file).
    service: str = ""
    # Where the other service hands the export out, opened from the first step.
    export_url: str = ""
    # What draws this way in on the service's page: a file by default.
    road_template: str = "imports/components/roads/file.html"
    # How the review page words what the file held with nowhere to go: kind in
    # :attr:`Extras.left_out` to a line.
    left_out_words: dict = field(default_factory=dict)
    # The parts a multi-file source asks for, each in its own field; its reader gets a mapping of
    # part key to files.
    parts: tuple[Part, ...] = ()
    # The sites an entry's link may lead to; a link elsewhere, from an uploaded file, is dropped.
    link_hosts: tuple[str, ...] = ()
    # How large a file may be, where a source's files run larger than the rest.
    max_bytes: int | None = None
    # False for a source a worker reads off the member's account: never offered for upload.
    uploaded: bool = True
    # For a road reached by signing in: what it says of the member the page is drawn for.
    road_state: object = None

    @property
    def service_key(self) -> str:
        return self.service or self.key

    def state(self, user) -> dict:
        """Return what this way in says about ``user``, for a source that says anything.

        Nothing for a visitor without an account (``None``).
        """
        return self.road_state(user) if self.road_state is not None and user is not None else {}

    def entries(self, fileobj) -> list[Entry] | None:
        """Return what the file holds, or ``None`` if it is not this source's.

        ``fileobj`` is the upload, or for a source sent in parts, each part's files by key.
        """
        return self.read(fileobj)

    def left_out_lines(self, left_out: dict) -> list[str]:
        return [
            str(self.left_out_words[kind](count))
            for kind, count in (left_out or {}).items()
            if kind in self.left_out_words and count
        ]

    def extras(self, fileobj) -> Extras:
        """Return the lists the file holds and whether it is whole, if the source says."""
        return self.read_extras(fileobj) if self.read_extras is not None else Extras()


def _letterboxd() -> Source:
    from connectors.letterboxd_export import LETTERBOXD_HOSTS

    from .letterboxd import extras, read

    return Source(
        key="letterboxd",
        label=_("Letterboxd"),
        hint=_("Settings → Data → Export your data"),
        export_url="https://letterboxd.com/settings/data/",
        accepts=".zip",
        read=read,
        read_extras=extras,
        link_hosts=LETTERBOXD_HOSTS,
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
        link_hosts=("myanimelist.net",),
    )


def _jellyfin() -> Source:
    from .jellyfin import read

    return Source(
        key="jellyfin",
        label=_("Jellyfin"),
        # Jellyfin has no export: the file is what its API answers, and only the road's template
        # says how to ask.
        hint="",
        accepts=".json",
        read=read,
        road_template="imports/components/roads/jellyfin_file.html",
    )


def _trakt() -> Source:
    from .trakt import extras, read

    return Source(
        key="trakt",
        label=_("Trakt"),
        hint=_("Settings → Data → Export now"),
        export_url="https://app.trakt.tv/settings/data",
        accepts=".zip",
        read=read,
        read_extras=extras,
    )


def _tautulli() -> Source:
    from .tautulli import read

    return Source(
        key="tautulli",
        label=_("Tautulli"),
        # No export: the file is an API answer, which only the road's template says how to ask for.
        hint="",
        accepts=".json",
        read=read,
        service="plex",
        road_template="imports/components/roads/tautulli_file.html",
        max_bytes=32 * 1024 * 1024,
    )


def _plex() -> Source:
    from imports.plex import road_state

    from .plex import read

    return Source(
        key="plex",
        label=_("Plex"),
        hint="",
        accepts="",
        read=read,
        uploaded=False,
        road_template="imports/components/roads/plex.html",
        road_state=road_state,
    )


# Built on demand: the models import this module for the field's choices and must not drag in
# every reader.
_BUILDERS = {
    "letterboxd": _letterboxd,
    "trakt": _trakt,
    "mal": _myanimelist,
    "jellyfin": _jellyfin,
    "plex": _plex,
    "tautulli": _tautulli,
}

# Picker and pipeline read this one list: two lists that disagreed would offer an unreadable
# source.
SOURCE_CHOICES = [
    ("letterboxd", _("Letterboxd")),
    ("trakt", _("Trakt")),
    ("mal", _("MyAnimeList")),
    ("jellyfin", _("Jellyfin")),
    ("plex", _("Plex")),
    ("tautulli", _("Tautulli")),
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


def uploaded_sources() -> list[Source]:
    """Return the sources a member hands a file to, in the picker's order."""
    return [found for found in sources() if found.uploaded]


def parse_date(value: str) -> datetime.date | None:
    """Read a plain ``YYYY-MM-DD`` day, returning ``None`` for anything else (empty or placeholder
    cells).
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
    "Extras",
    "ListDraft",
    "Part",
    "Refused",
    "Source",
    "parse_date",
    "refusing_archives",
    "source",
    "sources",
    "uploaded_sources",
]
