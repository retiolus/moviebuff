"""Taking viewings back, and remembering what was taken back."""

from __future__ import annotations

from django.db import transaction
from django.db.models import Max, Q

from moviebuff.shelf_rows import (
    asks_before_retracting,
    retract,
    stated_at,
    within_correction_window,
)

from ..models import (
    TvProgress,
    TvSeason,
    TvShow,
    TvWatch,
    TvWatchRemoval,
    TvWatchSession,
)
from .progress import clear_progress, recompute_progress
from .publishing import watches_taken_back


def remember_taken_back(watches) -> None:
    """Keep the subject, the day and the source of each of these viewings being taken back.

    Whatever becomes of the rows — marked, or destroyed with their note — a source
    that sent one of them again must find that the member took it back, rather than
    put it straight back on their diary.
    """
    TvWatchRemoval.objects.bulk_create(
        TvWatchRemoval(
            user_id=watch.user_id,
            show_id=watch.show_id,
            season_id=watch.season_id,
            episode_id=watch.episode_id,
            watched_date=watch.watched_date,
            watched_precision=watch.watched_precision,
            source=watch.source,
        )
        for watch in watches
    )


def remove_viewing(watch, *, forget=False) -> None:
    """Take one viewing back by the shelf rule, and remember it was taken back."""
    take_back([watch], forget=forget)


def take_back(watches, *, forget=False) -> None:
    """Take these viewings back by the shelf rule, and say so once for them all."""
    watches = list(watches)
    if not watches:
        return
    # Judged before any goes: an episode is as young as its evening's last tick.
    young = [within_correction_window(watch) for watch in watches]
    with transaction.atomic():
        remember_taken_back(watches)
        destroyed, kept = [], []
        for watch, slip in zip(watches, young, strict=True):
            (destroyed if retract(watch, forget=forget or slip) else kept).append(watch)
        watches_taken_back(destroyed=destroyed, kept=kept, forget=forget)


def viewings_under(user, subject):
    """The member's viewings of ``subject`` and of everything under it."""
    if isinstance(subject, TvShow):
        reach = Q(show=subject) | Q(season__show=subject) | Q(episode__season__show=subject)
    elif isinstance(subject, TvSeason):
        reach = Q(season=subject) | Q(episode__season=subject)
    else:
        reach = Q(episode=subject)
    return TvWatch.objects.filter(reach, user=user).select_related("user", "activity", "session")


def _containers_under(subject) -> list:
    """``subject`` and the seasons under it."""
    if isinstance(subject, TvShow):
        return [subject, *subject.seasons.all()]
    if isinstance(subject, TvSeason):
        return [subject]
    return []


def _oldest_old_post(watches, standings=()):
    """When the oldest post older than the hour among these entries was made, if any."""
    rows = [*watches.exclude(ap_object_id=""), *standings]
    rows += TvWatchSession.objects.filter(
        pk__in=watches.filter(ap_object_id="").values("session"), activity__isnull=False
    ).annotate(latest_tick_at=Max("ticks__created_at", filter=Q(ticks__removed_at__isnull=True)))
    return min((stated_at(row) for row in rows if asks_before_retracting(row)), default=None)


def old_post_under(user, subject):
    """When the oldest post older than the hour under ``subject`` was made; ``None``: one press."""
    return _oldest_old_post(viewings_under(user, subject), _standings_under(user, subject))


def _standings_under(user, subject):
    """The standings the member typed on ``subject`` and the seasons under it."""
    if isinstance(subject, TvShow):
        reach = Q(show=subject) | Q(season__show=subject)
    elif isinstance(subject, TvSeason):
        reach = Q(season=subject)
    else:
        return []
    return list(TvProgress.objects.live().filter(reach, user=user, derived=False))


def unmark_watched(user, subject, *, forget=False):
    """Take ``subject`` out of watched with everything under it and its typed standings."""
    take_back(viewings_under(user, subject), forget=forget)
    for container in _containers_under(subject):
        clear_progress(user, container, forget=forget)
    recompute_progress(user, subject)


def untickable(user, episodes):
    """Every viewing of these episodes."""
    return TvWatch.objects.filter(user=user, episode__in=episodes).select_related(
        "user", "activity", "session"
    )


def old_post_unticked(user, episodes):
    """When the oldest post older than the hour among these episodes was made, if any."""
    return _oldest_old_post(untickable(user, episodes))


def untick_episodes(user, episodes, *, forget=False):
    """Take back every viewing of these episodes, by the shelf rule."""
    episodes = list(episodes)
    if episodes:
        take_back(untickable(user, episodes), forget=forget)


def _bare_ticks_under(user, subject):
    """The plain episode ticks below a show or a season, and none of the deliberate ones.

    A tick that published a note of its own is not part of any sweep, whatever it
    carries: somebody logged that episode and it said so on every server holding
    it.
    """
    watches = TvWatch.objects.filter(
        user=user, rating__isnull=True, review="", activity__isnull=True
    )
    if isinstance(subject, TvShow):
        return watches.filter(episode__season__show=subject)
    if isinstance(subject, TvSeason):
        return watches.filter(episode__season=subject)
    return TvWatch.objects.none()


def clear_ticks_from(user, subject, source):
    """Drop only the plain ticks one source swept in below a show or a season.

    What a connection takes back is what it wrote, and never what the member did.
    A viewing arriving from their media server carries its own name down onto every
    episode it ticks off, so the rows it is answerable for can be told from the
    ones somebody sat and ticked here — which is the difference between undoing
    an unwatch on the far side and quietly erasing an evening of theirs.

    A tick with a reference on it is not part of any sweep either, whoever wrote
    it. A sweep names the viewing above and leaves the episodes below it unnamed —
    one reference names one item on the far side, and twenty of them cannot share
    it — so an episode carrying one of its own is an episode that was watched and
    reported in its own right. Somebody unmarking a series months later is not
    unsaying every episode of it they scrobbled along the way.
    """
    with transaction.atomic():
        gone = list(
            _bare_ticks_under(user, subject)
            .filter(source=source, source_ref="")
            .select_related("user", "activity", "session")
        )
        remember_taken_back(gone)
        TvWatch.objects.filter(pk__in=[watch.pk for watch in gone]).delete()
        watches_taken_back(destroyed=gone)
