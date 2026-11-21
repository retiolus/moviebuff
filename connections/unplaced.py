"""What a member's server reported that nothing here could place, and what to offer them.

Read for the settings panel, so nothing here reaches the network: what a suggestion
needs from TMDB was fetched by the worker that settled the event, in
:mod:`connections.links`. Nothing here decides anything either. A suggestion is
something to confirm, and it can be wrong in ways only the member can see: a next
episode is only the next if they did not skip one.

An item is one title on the far side, however many events it sent. A group is what
a member would answer in one go: a season of a series, or one film.
"""

from __future__ import annotations

from dataclasses import dataclass, field, replace

from connectors.plugin_payload import (
    EPISODE_ITEM,
    MARK_PLAYED,
    MARK_UNPLAYED,
    SCROBBLE,
    Watch,
    read,
)
from fedi.services.tv import episode_code
from moviebuff.viewing_dates import NEWEST_FIRST
from moviebuff.viewings import Held
from movies.utils import tmdb_poster_url
from tv.models import (
    PROVIDER_IMDB,
    PROVIDER_TMDB,
    PROVIDER_TVDB,
    TMDB_SEASONS,
    TvEpisode,
    TvShow,
    TvSourceNumbering,
    TvWatch,
)
from tv.selectors import resolve_subject
from tv.services.viewings import has_aired

from .entries import together
from .models import InboxEvent, MediaServerConnection, TitleLink

_WATCHED = (SCROBBLE, MARK_PLAYED)
_ABOUT_WATCHING = (*_WATCHED, MARK_UNPLAYED)
_SERIES_PROVIDERS = (PROVIDER_TMDB, PROVIDER_TVDB, PROVIDER_IMDB)

# How much is asked at once. The settings page draws this on every visit and a
# member's server decides how much of it there is, so the rest waits its turn: a
# question answered brings the next one up.
GROUPS_SHOWN = 10
ITEMS_SHOWN = 20
LINKS_SHOWN = 100

# Past these a number is not a place in anything, whatever a server sent.
_MOST_SEASONS = 1_000
_MOST_EPISODES = 100_000


def series_key(watch: Watch) -> str:
    """Name a series the same way across its events, by a number if it has one."""
    for provider in (*_SERIES_PROVIDERS, *sorted(watch.series_ids)):
        value = watch.series_ids.get(provider)
        if value:
            return f"{provider}:{value}"[:200]
    return f"title:{watch.series_title}"[:200]


def item_key(watch: Watch) -> str | None:
    """Name the title an event is about, or ``None`` if it cannot be linked to anything.

    An episode by its series and its two numbers rather than by the id it arrived
    with: one with no numbers of its own is named after its title, and a server can
    call every episode of a season "ToonsHub".
    """
    if watch.is_movie:
        # With no name and no number on it, two films would be one here.
        return f"movie|{watch.item_id}"[:255] if watch.ids or watch.title else None
    if watch.item_kind != EPISODE_ITEM or not _is_a_place(watch):
        return None
    # With no name and no number on the series, two series would be one here.
    if not (watch.series_ids or watch.series_title):
        return None
    return f"episode|{series_key(watch)}|{watch.season_number}|{watch.episode_number}"


def _is_a_place(watch) -> bool:
    season, episode = watch.season_number, watch.episode_number
    if season is None or episode is None:
        return False
    return 0 <= season <= _MOST_SEASONS and 1 <= episode <= _MOST_EPISODES


def named_by_link(watch: Watch) -> Watch:
    """Return an event as it reads once a link answers for it.

    What a viewing is referred to by is otherwise the event's own id, which for a
    title with no numbers on it is its name. A server can give every episode the
    same one, and can rename any of them, and then a take-back no longer finds the
    viewing. What a link is filed under has neither problem.
    """
    return replace(watch, item_id=item_key(watch))


def season_key(series: str, season_number: int) -> str:
    return f"season|{series}|{season_number}"


def series_link_key(series: str) -> str:
    return f"series|{series}"


@dataclass
class Item:
    """One unplaced title and every event it sent, oldest first."""

    key: str
    events: list = field(default_factory=list)
    # The events that said it was watched since it was last said it was not, with
    # what they read as.
    viewings: list = field(default_factory=list)
    last_word: str = ""
    proposal: TvEpisode | None = None
    candidates: list = field(default_factory=list)

    @property
    def event(self) -> InboxEvent:
        return self.events[-1]

    @property
    def still_watched(self) -> bool:
        return bool(self.viewings) and self.last_word in _WATCHED

    @property
    def watch(self) -> Watch:
        return self.viewings[-1][1] if self.viewings else read(self.event.body)

    @property
    def seen_at(self):
        """When the server said it was watched, as the member would recognise the evening."""
        return self.viewings[-1][0].created_at if self.viewings else self.event.created_at

    @property
    def code(self) -> str:
        watch = self.watch
        return "" if watch.is_movie else episode_code(watch.season_number, watch.episode_number)

    @property
    def pair(self) -> str:
        return f"{self.event.pk}:{self.proposal.pk}" if self.proposal else ""

    @property
    def proposal_code(self) -> str:
        if self.proposal is None:
            return ""
        return episode_code(self.proposal.season.season_number, self.proposal.episode_number)


@dataclass
class Group:
    """What a member answers in one go."""

    title: str
    items: list
    # Every waiting title of this season, of which ``items`` are the ones asked now.
    waiting: int = 0
    season_number: int | None = None
    show: TvShow | None = None
    is_film: bool = False
    # Every suggestion sits the same distance from the number the server gives it,
    # in one TMDB season, so saying so for the whole season means something.
    one_offset: bool = False

    @property
    def proposed(self) -> list:
        return [item for item in self.items if item.proposal]

    @property
    def can_be_named(self) -> bool:
        return self.is_film or self.show is None

    @property
    def more_waiting(self) -> int:
        return max(self.waiting - len(self.items), 0)

    @property
    def candidates(self) -> list:
        kept = next((item.candidates for item in reversed(self.items) if item.candidates), [])
        return [{**one, "poster_url": tmdb_poster_url(one["poster_path"])} for one in kept]


@dataclass
class Unplaced:
    groups: list = field(default_factory=list)
    # Groups beyond those shown, which come up as those are answered.
    more_groups: int = 0
    # Not something a link can answer: a title the entry rules hold back, a season or a
    # series marked whole, or an event that could no longer be read.
    others: list = field(default_factory=list)


def held_items(connection: MediaServerConnection) -> tuple[dict, list]:
    """Return a connection's unresolved events by title, and those naming no title."""
    items = {}
    others = []
    marks = []
    for event in connection.events.filter(status=InboxEvent.UNRESOLVED).order_by("pk"):
        watch = read(event.body)
        key = item_key(watch) if watch is not None else None
        if key is None or event.held not in ("", Held.NOT_OUT):
            # A rewatch is answered for everything one mark covered, so it is asked once.
            if event.held != Held.REWATCH or watch.item_kind != EPISODE_ITEM:
                others.append(event)
            elif not any(
                key == series_key(watch) and together(at, watch.played_at) for key, at in marks
            ):
                marks.append((series_key(watch), watch.played_at))
                others.append(event)
            continue
        item = items.setdefault(key, Item(key))
        item.events.append(event)
        if event.candidates:
            item.candidates = event.candidates
        if watch.event in _ABOUT_WATCHING:
            item.last_word = watch.event
        if watch.event == MARK_UNPLAYED:
            item.viewings.clear()
        if watch.event in _WATCHED:
            item.viewings.append((event, watch))
    return items, others


def read_unplaced(connection: MediaServerConnection) -> Unplaced:
    """Return what the panel asks a member about.

    A title whose last word was that it was not watched is not asked about. Neither
    is one that only ever got a rating, which says nothing about a viewing.
    """
    items, others = held_items(connection)
    wanted = [item for item in items.values() if item.still_watched]
    seasons: dict = {}
    films = []
    for item in wanted:
        watch = item.watch
        if watch.is_movie:
            films.append(item)
        else:
            seasons.setdefault((series_key(watch), watch.season_number), []).append(item)
    waiting = [
        *((item.event.pk, None, [item]) for item in films),
        *((members[0].event.pk, key, members) for key, members in seasons.items()),
    ]
    waiting.sort(key=lambda one: one[0])
    groups = []
    for _pk, key, members in waiting[:GROUPS_SHOWN]:
        if key is None:
            watch = members[0].watch
            groups.append(Group(title=watch.title, items=members, waiting=1, is_film=True))
        else:
            groups.append(_season_group(connection, *key, members))
    return Unplaced(
        groups=groups,
        more_groups=max(len(waiting) - GROUPS_SHOWN, 0),
        others=others[:GROUPS_SHOWN],
    )


def titles_waiting(connection: MediaServerConnection) -> int:
    """Count what the panel would ask a member about, titles and unreadable events alike."""
    items, others = held_items(connection)
    return sum(1 for item in items.values() if item.still_watched) + len(others)


def titles_waiting_for(user) -> int:
    """Count what a member is asked about across every server they connected.

    Drawn in the bar on every page, so a member with nothing waiting costs one
    indexed query and nothing is read out of a body.
    """
    if not InboxEvent.objects.filter(connection__user=user, status=InboxEvent.UNRESOLVED).exists():
        return 0
    return sum(titles_waiting(connection) for connection in user.server_connections.all())


def _season_group(connection, series, season_number, members) -> Group:
    members.sort(key=lambda item: item.watch.episode_number)
    show = show_of(connection, members[0].watch)
    group = Group(
        title=members[0].watch.series_title,
        items=members[:ITEMS_SHOWN],
        waiting=len(members),
        season_number=season_number,
        show=show,
    )
    if show is not None:
        _suggest(connection, group, series)
        group.one_offset = _one_offset(group)
    return group


def show_of(connection: MediaServerConnection, watch: Watch) -> TvShow | None:
    """Return the series an event belongs to, by its numbers or by what the member said."""
    for provider in _SERIES_PROVIDERS:
        subject = resolve_subject(provider, watch.series_ids.get(provider))
        # The secondary table holds seasons and episodes under providers of their
        # own, and a number landing on one of those is not this series.
        if isinstance(subject, TvShow):
            return subject
    link = TitleLink.objects.filter(
        connection=connection, key=series_link_key(series_key(watch))
    ).first()
    return link.show if link is not None else None


def _suggest(connection, group, series) -> None:
    """Put a suggestion on each item that has one, from the surest answer to the loosest.

    What the member said themselves, then what the numbers mean in the order a live
    event reads them (:func:`tv.numbering.episode_at`), and only then a count from the
    last viewing, which goes wrong for anybody who logged further by hand.

    In an order of the whole series rather than of one season, so that the episode
    after a season's last is the next season's first.
    """
    episodes = list(
        TvEpisode.objects.filter(season__show=group.show, season__season_number__gt=0)
        .select_related("season")
        .order_by("season__season_number", "episode_number")
    )
    place = {episode.pk: index for index, episode in enumerate(episodes)}
    linked = list(
        TitleLink.objects.filter(
            connection=connection,
            series_key=series,
            season_number=group.season_number,
            episode__isnull=False,
        )
    )
    crossed = list(
        TvSourceNumbering.objects.filter(
            episode__season__show=group.show,
            ordering_scheme=TMDB_SEASONS,
            season_number=group.season_number,
        )
    )
    own = {
        episode.episode_number: place[episode.pk]
        for episode in episodes
        if episode.season.season_number == group.season_number and has_aired(episode)
    }
    after_the_last = _place_after_last_viewing(connection.user, group.show, place)
    first_number = group.items[0].watch.episode_number
    offered = set()
    for item in group.items:
        number = item.watch.episode_number
        position = _first_known(
            _place_beside_a_link(number, linked, place),
            *(place.get(row.episode_id) for row in crossed if row.episode_number == number),
            own.get(number),
            _place_beside_a_link(number, crossed, place),
            None if after_the_last is None else after_the_last + number - first_number,
        )
        if position is None or not 0 <= position < len(episodes):
            continue
        episode = episodes[position]
        # Nobody has seen next month's episode, whatever the numbers say. And two
        # links counting towards each other can land on the same one, which can only
        # be right for one of the two.
        if has_aired(episode) and episode.pk not in offered:
            offered.add(episode.pk)
            item.proposal = episode


def _first_known(*places) -> int | None:
    return next((place for place in places if place is not None), None)


def _place_beside_a_link(number, linked, place) -> int | None:
    """Count from the nearest episode of this season the member has already linked."""
    known = [link for link in linked if link.episode_id in place]
    if not known:
        return None
    nearest = min(known, key=lambda link: abs(link.episode_number - number))
    return place[nearest.episode_id] + number - nearest.episode_number


def _place_after_last_viewing(user, show, place) -> int | None:
    last = (
        TvWatch.objects.filter(
            user=user, episode__season__show=show, episode__season__season_number__gt=0
        )
        .order_by(*NEWEST_FIRST)
        .first()
    )
    return place[last.episode_id] + 1 if last is not None and last.episode_id in place else None


def _one_offset(group) -> bool:
    proposed = group.proposed
    if not proposed:
        return False
    answers = {
        (item.proposal.season_id, item.proposal.episode_number - item.watch.episode_number)
        for item in proposed
    }
    return len(answers) == 1


@dataclass(frozen=True)
class LinkRow:
    """One thing a member has said, in the words the panel shows it in."""

    pk: int
    title: str
    detail: str = ""


def link_rows(connection: MediaServerConnection) -> list[LinkRow]:
    """Return what a member has linked lately, so that a wrong answer can be taken back."""
    links = TitleLink.objects.filter(connection=connection).select_related(
        "movie", "show", "season__show", "episode__season__show"
    )
    return [_link_row(link) for link in links[:LINKS_SHOWN]]


def _link_row(link) -> LinkRow:
    if link.movie is not None:
        return LinkRow(link.pk, link.movie.title)
    if link.show is not None:
        return LinkRow(link.pk, link.show.title)
    if link.season is not None:
        sign = "+" if link.offset >= 0 else "\N{MINUS SIGN}"
        return LinkRow(
            link.pk,
            link.season.show.title,
            f"{episode_code(link.season_number, None)} → "
            f"{episode_code(link.season.season_number, None)} ({sign}{abs(link.offset)})",
        )
    return LinkRow(
        link.pk,
        link.episode.season.show.title,
        f"{episode_code(link.season_number, link.episode_number)} → "
        f"{episode_code(link.episode.season.season_number, link.episode.episode_number)}",
    )
