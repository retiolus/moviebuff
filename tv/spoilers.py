"""How far a member has got into each series they mean to see, and what lies past it.

Guarded while under way or on the watchlist; position is the furthest episode logged.
"""

from __future__ import annotations

from dataclasses import dataclass, field

from fedi.services.tv import episode_code

from .models import TvEpisode, TvProgress, TvSeason, TvWatch, TvWatchlist

SPECIALS = 0


@dataclass
class Position:
    """Where a member stands in one series they are guarded on."""

    # The furthest (season, episode) logged outside the specials, or None.
    furthest: tuple[int, int] | None = None
    # Seasons whose standing says every episode is seen, logged or not.
    seasons_done: set[int] = field(default_factory=set)
    # The specials logged, by episode number.
    specials_seen: set[int] = field(default_factory=set)

    @property
    def finished_through(self) -> int:
        """The last season of the run the member's standing says they finished."""
        return max(self.seasons_done - {SPECIALS}, default=0)

    @property
    def label(self) -> str:
        """Say where the member is, the way an episode is written everywhere."""
        return episode_code(*self.furthest) if self.furthest else ""

    def where(self) -> dict:
        """Say where the member is, for the line folded words are read behind.

        The furthest episode logged, or the last season finished: marking a season ticks nothing.
        """
        if self.furthest and self.furthest[0] > self.finished_through:
            return {"at": self.label}
        if self.finished_through:
            return {"season": self.finished_through}
        return {"at": self.label}

    def is_behind(self, season, episode=None) -> bool:
        """Whether a post about this season or episode is ahead of the member.

        A season is ahead until finished, or until the member has moved on to a later one.
        """
        if season is None or season in self.seasons_done:
            return False
        if season == SPECIALS:
            return episode is None or episode not in self.specials_seen
        if season <= self.finished_through:
            return False
        if self.furthest is None:
            return True
        if episode is None:
            return self.furthest[0] <= season
        return self.furthest < (season, episode)


def positions(user) -> dict[int, Position]:
    """Map each series the member is guarded on to where they stand in it, in five queries."""
    if not user.is_authenticated:
        return {}
    progress = TvProgress.objects.live().filter(user=user)
    finished = set(
        progress.filter(show__isnull=False, state=TvProgress.WATCHED).values_list(
            "show_id", flat=True
        )
    )
    under_way = set(
        progress.filter(show__isnull=False, state=TvProgress.WATCHING).values_list(
            "show_id", flat=True
        )
    )
    meant = set()
    for show_id, season_show_id in (
        TvWatchlist.objects.live().filter(user=user).values_list("show_id", "season__show_id")
    ):
        meant.add(show_id or season_show_id)
    guarded = (under_way | meant) - finished - {None}
    if not guarded:
        return {}

    found = {show_id: Position() for show_id in guarded}
    seen = TvWatch.objects.filter(user=user, episode__season__show_id__in=guarded).values_list(
        "episode__season__show_id", "episode__season__season_number", "episode__episode_number"
    )
    for show_id, season, episode in seen:
        here = found[show_id]
        if season == SPECIALS:
            here.specials_seen.add(episode)
        elif here.furthest is None or here.furthest < (season, episode):
            here.furthest = (season, episode)
    done = progress.filter(season__show_id__in=guarded, state=TvProgress.WATCHED).values_list(
        "season__show_id", "season__season_number"
    )
    for show_id, season in done:
        found[show_id].seasons_done.add(season)
    return found


def spoiler_on(user, subject) -> dict:
    """Return where ``user`` stands, when what is said about ``subject`` is past them.

    Empty when not, for a whole series, or when they asked to read everything.
    """
    profile = getattr(user, "userprofile", None) if user.is_authenticated else None
    if not getattr(profile, "hides_spoilers", False):
        return {}
    if isinstance(subject, TvEpisode):
        show_id = subject.season.show_id
        season, episode = subject.season.season_number, subject.episode_number
    elif isinstance(subject, TvSeason):
        show_id, season, episode = subject.show_id, subject.season_number, None
    else:
        return {}
    position = positions(user).get(show_id)
    if position is None or not position.is_behind(season, episode):
        return {}
    return position.where()
