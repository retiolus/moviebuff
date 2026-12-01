"""A finished season is dated by the day it was finished."""

from __future__ import annotations

from fedi.services.pieces import WIRE_COMPLETE
from moviebuff.viewing_dates import Precision
from moviebuff.visibility import sayable_in

from ..models import TvEpisode, TvProgress, TvSeason, TvShow, TvWatch, TvWatchSession
from ..selectors import logged_watch, progress_includes_specials, progress_state
from .notes import said
from .progress import is_finished, seasons_counted


def finish_already_said(user, subject, visibility) -> bool:
    """Whether the member finished ``subject`` and told so to whoever ``visibility`` reaches.

    A hand-set or import-counted standing published nothing: a standing note must say it.
    """
    if isinstance(subject, TvEpisode) or progress_state(user, subject) != TvProgress.WATCHED:
        return False
    told = {
        "user": user,
        "activity__deleted_at__isnull": True,
        "activity__visibility__in": sayable_in(visibility),
    }
    if isinstance(subject, TvSeason):
        return _season_finish_told(subject, told)
    if TvWatchSession.objects.filter(
        **told, show=subject, activity__payload__object__watchState=WIRE_COMPLETE
    ).exists():
        return True
    seasons = seasons_counted(user, subject).filter(episodes__isnull=False).distinct()
    return seasons.exists() and all(_season_finish_told(season, told) for season in seasons)


def _season_finish_told(season, told) -> bool:
    """Whether a note matching ``told`` said ``season`` was finished.

    An evening of one episode is "complete" about that episode, not about the season.
    """
    complete = {"activity__payload__object__watchState": WIRE_COMPLETE}
    stood = {"activity__payload__object__tv__stands": WIRE_COMPLETE}
    return (
        TvWatchSession.objects.filter(**told, season=season, **complete).exists()
        or TvWatch.objects.filter(**told, season=season, **complete).exists()
        or TvWatch.objects.filter(**told, episode__season=season, **stood).exists()
        or TvWatchSession.objects.filter(**told, episode__season=season, **stood).exists()
    )


def carry_completion_up(user, subject) -> list:
    """Move a finished season or show to the day its last episode was seen.

    Only an existing viewing, and only forwards; returns each moved, with what it said before.
    """
    if isinstance(subject, TvEpisode):
        season, show = subject.season, subject.season.show
    elif isinstance(subject, TvSeason):
        season, show = subject, subject.show
    elif isinstance(subject, TvShow):
        season, show = None, subject
    else:
        return []
    containers = [season, show] if season is not None else [show]
    return [moved for moved in (_redate_if_finished(user, c) for c in containers) if moved]


def _redate_if_finished(user, subject):
    """Date ``subject``'s viewing by its last episode, when every one is seen."""
    entry = logged_watch(subject, user)
    # A month, a year or no date is the member's rough answer: an episode's tick does not sharpen
    # it.
    if entry is None or entry.watched_precision != Precision.DAY:
        return None
    finished = finished_on(user, subject)
    if finished is None:
        return None
    moment, precision, zone = finished
    if precision != Precision.DAY or moment <= entry.watched_date:
        return None
    was = said(entry)
    entry.watched_date, entry.watched_zone = moment, zone
    entry.save()
    return entry, was


def finished_on(user, subject):
    """When the member saw the last of a season or a series, once every episode is seen.

    ``(moment, precision, zone)``: ``(None, UNKNOWN, "")`` when none is dated, ``None`` while one is
    unseen; specials only if counted.
    """
    if isinstance(subject, TvEpisode) or not is_finished(user, subject):
        return None
    if isinstance(subject, TvSeason):
        viewings = TvWatch.objects.filter(user=user, episode__season=subject)
    else:
        viewings = TvWatch.objects.filter(user=user, episode__season__show=subject)
        if not progress_includes_specials(user):
            viewings = viewings.exclude(episode__season__season_number=0)
    last = (
        viewings.filter(watched_date__isnull=False)
        .order_by("-watched_date")
        .values_list("watched_date", "watched_precision", "watched_zone")
        .first()
    )
    return last or (None, Precision.UNKNOWN, "")


def last_episode_seen(user, subject) -> tuple:
    """The latest moment any episode under ``subject`` was logged, and its zone."""
    under = (
        {"episode__season": subject}
        if isinstance(subject, TvSeason)
        else {"episode__season__show": subject}
    )
    latest = (
        TvWatch.objects.filter(user=user, watched_date__isnull=False, **under)
        .order_by("-watched_date")
        .values_list("watched_date", "watched_zone")
        .first()
    )
    return latest or (None, "")
