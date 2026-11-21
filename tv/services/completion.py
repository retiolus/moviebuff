"""A finished season is dated by the day it was finished."""

from __future__ import annotations

from django.db.models import Max

from fedi.services.pieces import WIRE_COMPLETE
from moviebuff.viewing_dates import Precision
from moviebuff.visibility import sayable_in

from ..models import TvEpisode, TvProgress, TvSeason, TvShow, TvWatch, TvWatchSession
from ..selectors import logged_watch, progress_includes_specials, progress_state
from .progress import _seasons_counted


def finish_already_said(user, subject, visibility) -> bool:
    """Whether the member finished ``subject`` and told so to whoever ``visibility`` reaches.

    What makes a grade or words given now a rating or a review of it rather than
    the post that finishes it. Watched is not enough: a standing set by hand, or
    counted from an import's ticks, published nothing. Told means a note still
    standing, readable by everyone the new one reaches, that said this very
    subject finished — a season by its own evening or episode notes, a series by
    an evening over it or by every one of its seasons.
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
    seasons = _seasons_counted(user, subject).filter(episodes__isnull=False).distinct()
    return seasons.exists() and all(_season_finish_told(season, told) for season in seasons)


def _season_finish_told(season, told) -> bool:
    """Whether a note matching ``told`` said ``season`` was finished.

    An evening over the season says it in its own ``watchState``; an episode,
    alone or as an evening of one, says where its season stood in ``stands``; a
    viewing of the season says it in its own ``watchState``. An evening of one
    episode is always "complete" about that episode, so its ``watchState`` says
    nothing about the season.
    """
    complete = {"activity__payload__object__watchState": WIRE_COMPLETE}
    stood = {"activity__payload__object__tv__stands": WIRE_COMPLETE}
    return (
        TvWatchSession.objects.filter(**told, season=season, **complete).exists()
        or TvWatch.objects.filter(**told, season=season, **complete).exists()
        or TvWatch.objects.filter(**told, episode__season=season, **stood).exists()
        or TvWatchSession.objects.filter(**told, episode__season=season, **stood).exists()
    )


def carry_completion_up(user, subject) -> None:
    """Move a finished season or show to the day its last episode was seen.

    A season is marked watched on the day the member marks it, and that used to
    be the end of it. But a season still airing can only be marked as far as it
    has aired — the picker offers what is out and leaves the rest — so a member
    who marks a run part-way through finishes it weeks later, one episode at a
    time. The season went on saying it was watched the day they started, here
    and on every server the note had reached.

    Only a viewing the member already holds is moved, and only forwards. Ticking
    an episode is not a way of claiming the season, and a season logged after
    its last episode was seen was logged when the member says it was.
    """
    if isinstance(subject, TvEpisode):
        season, show = subject.season, subject.season.show
    elif isinstance(subject, TvSeason):
        season, show = subject, subject.show
    elif isinstance(subject, TvShow):
        season, show = None, subject
    else:
        return
    if season is not None:
        _redate_if_finished(user, season)
    _redate_if_finished(user, show)


def _redate_if_finished(user, subject) -> None:
    """Date ``subject``'s viewing by its last episode, when every one is seen."""
    entry = logged_watch(subject, user)
    # A month, a year or no date at all is the member's own rough answer, and the
    # day an episode under it was ticked does not make it any more precise.
    if entry is None or entry.watched_precision != Precision.DAY:
        return
    finished = finished_on(user, subject)
    if finished is None:
        return
    moment, precision = finished
    if precision != Precision.DAY or moment <= entry.watched_date:
        return
    # Saved whole rather than through update_fields: the note that carries this
    # viewing is rewritten by the receiver on the way out, and it reads the row.
    entry.watched_date = moment
    entry.save()


def _is_finished(user, subject) -> bool:
    """Whether the member has logged every episode a subject holds."""
    if isinstance(subject, TvSeason):
        seasons = [subject]
    else:
        seasons = subject.seasons.all()
        if not progress_includes_specials(user):
            # The member's own answer about the specials, the same one the count
            # reads. The two used to disagree: this always dropped them, so a
            # member who counts them had a series redated as finished while the
            # standing beside it still said "watching".
            seasons = seasons.exclude(season_number=0)
        seasons = list(seasons)
    if not seasons:
        return False
    for season in seasons:
        total = max(season.episode_count, season.episodes.count())
        if not total:
            return False
        seen = (
            TvWatch.objects.filter(user=user, episode__season=season)
            .values("episode")
            .distinct()
            .count()
        )
        if seen < total:
            return False
    return True


def finished_on(user, subject):
    """When the member saw the last of a season or a series, once they have seen every episode.

    What a viewing logged on a finished season says by default: a member who
    grades a season weeks after their last episode is telling us what they
    thought of it, not that they watched it again that evening. The latest
    dated episode viewing and how precise its date is, ``(None, UNKNOWN)`` when
    none of them is dated, ``None`` while some episode is still to be seen. A
    series is read without its specials when the member does not count them,
    as :func:`_is_finished` reads it.
    """
    if isinstance(subject, TvEpisode) or not _is_finished(user, subject):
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
        .values_list("watched_date", "watched_precision")
        .first()
    )
    return last or (None, Precision.UNKNOWN)


def last_episode_seen(user, subject):
    """The latest day any episode under ``subject`` was logged."""
    under = (
        {"episode__season": subject}
        if isinstance(subject, TvSeason)
        else {"episode__season__show": subject}
    )
    return TvWatch.objects.filter(user=user, **under).aggregate(last=Max("watched_date"))["last"]
