"""A run of episodes ticked off in one sitting."""

from __future__ import annotations

import datetime

from django.db import IntegrityError, transaction
from django.utils import timezone

from fedi.audience import narrower
from fedi.services.notes import withdraw_note
from moviebuff.shelf_rows import within_correction_window
from moviebuff.visibility import default_for

from ..models import TvEpisode, TvWatch, TvWatchSession
from .progress import recompute_progress
from .run_notes import publish_run, taken_down

# How long a run stays open, measured from its last tick so an evening is never cut in half.
BINGE_WINDOW = datetime.timedelta(hours=3)


def open_watch_session(user, episode, when, *, visibility=None, joining=None, sent=None):
    """Return the run this tick belongs to, opening one if the last has closed.

    Scoped to the series; another season, day or audience ends a run.
    """
    series = episode.season.show
    audience = visibility or default_for(user)
    if _joins(joining, episode, audience):
        return joining
    if timezone.localdate(when) != timezone.localdate():
        return _run_of_another_day(user, episode, when, audience)
    with transaction.atomic():
        session = _open_run(user, series)
        if session is not None:
            if (
                timezone.now() - session.last_tick_at < BINGE_WINDOW
                and not _left_the_season_behind(session, episode)
                and session.visibility == audience
                and not taken_down(session)
                and (
                    sent is None or session.activity is None or session.activity.backfilled != sent
                )
            ):
                return session
            # The run is over and says so, which frees its place. Through the queryset: a save would
            # rewrite the note, or publish one its author took down.
            TvWatchSession.objects.filter(pk=session.pk).update(closed_at=when)
            session.closed_at = when
        try:
            # The subject starts at the episode until the first tick settles it; the row has to name
            # something.
            with transaction.atomic():
                return TvWatchSession.objects.create(
                    user=user,
                    series=series,
                    episode=episode,
                    last_tick_at=when,
                    visibility=audience,
                )
        except IntegrityError:
            # Somebody opened the evening between the read and this insert: theirs is the run.
            return _open_run(user, series)


def _joins(run, episode, audience) -> bool:
    """Whether ``episode`` belongs in ``run``, where an earlier episode of its gesture went."""
    return (
        run is not None
        and run.series_id == episode.season.show_id
        and run.visibility == audience
        and not taken_down(run)
        and not _left_the_season_behind(run, episode)
    )


def _run_of_another_day(user, episode, when, audience):
    """Open a run, closed from the start, for an episode of another day than today."""
    return TvWatchSession.objects.create(
        user=user,
        series=episode.season.show,
        episode=episode,
        last_tick_at=when,
        visibility=audience,
        closed_at=timezone.now(),
    )


def _left_the_season_behind(session, episode) -> bool:
    """Whether this tick belongs to a season the run is not already on.
    Crossing into another ends the run: climbing to the series would rewrite "Finished Season 1".
    """
    seasons = set(session.ticks.values_list("episode__season_id", flat=True))
    return bool(seasons) and episode.season_id not in seasons


def _open_run(user, series):
    """Return the member's open run on this series, held against a second writer.

    Without the hold two ticks read the same run and settle over each other.
    """
    runs = TvWatchSession.objects.filter(user=user, series=series, closed_at__isnull=True)
    return runs.select_for_update().order_by("-last_tick_at").first()


def settle_watch_session(session, when, *, sent=None, rewrite_only=False):
    """Point a run at the nearest thing holding all of it, and let it speak.
    Called once ticks and standing are in place: the note reads them.
    """
    episodes = list(session.ticks.values_list("episode_id", "episode__season_id"))
    seasons = {season for _episode, season in episodes}
    session.show = session.season = session.episode = None
    if len(episodes) == 1:
        session.episode_id = episodes[0][0]
    elif len(seasons) == 1:
        session.season_id = seasons.pop()
    else:
        session.show = session.series
    # An earlier day joining today's evening does not take the evening back to it.
    session.last_tick_at = max(session.last_tick_at, when) if session.last_tick_at else when
    session.save()
    publish_run(session, sent=sent, rewrite_only=rewrite_only)
    return session


def resettle_after_a_tick_went(session_id, episode_id=None, arrived=None, forget=False) -> None:
    """Rewrite a run's note once one of its episodes was taken back, after the commit.

    An emptied run keeps its old post unless ``forget``; ``arrived`` dates a run its last tick left.
    """
    session = TvWatchSession.objects.filter(pk=session_id).select_related("user").first()
    if session is None:
        return
    episode = TvEpisode.objects.filter(pk=episode_id).first() if episode_id else None
    if episode is not None:
        recompute_progress(session.user, episode)
    # A media server unmarking a season sends an event per episode: the lock leaves one worker to
    # find the run empty, so the post is withdrawn once.
    with transaction.atomic():
        session = TvWatchSession.objects.select_for_update().filter(pk=session_id).first()
        if session is None:
            return
        if session.ticks.exists():
            settle_watch_session(session, session.last_tick_at, rewrite_only=True)
            return
        # Nothing left: it must not hold the next tick open. Within the correction window it goes;
        # past it the row stays, closed, as the link to its post.
        standing = session.activity is not None and not taken_down(session)
        if standing and not forget and not within_correction_window(session, arrived):
            TvWatchSession.objects.filter(pk=session.pk, closed_at__isnull=True).update(
                closed_at=timezone.now()
            )
            return
        if standing:
            withdraw_note(session.user, session.activity, session.ap_object_id)
        TvWatchSession.objects.filter(pk=session.pk).delete()


def redate_alone(session, when) -> None:
    """Move a run of one episode to the day that episode was really watched.

    Its post is rewritten to the new day, and the run closed.
    """
    session.last_tick_at = when
    if session.closed_at is None:
        session.closed_at = timezone.now()
    session.save(update_fields=["last_tick_at", "closed_at"])
    publish_run(session, rewrite_only=True)


def leave_watch_session(watch):
    """Take a viewing out of its run, and settle what is left of the run.
    A graded or reviewed episode leaves to carry its own note; an emptied run is kept, closed.
    """
    session = watch.session
    if session is None:
        return
    # Kept from some of the run's readers: they were told of an episode they may lose access to.
    moved = narrower(session.visibility, watch.visibility) != session.visibility
    watch.session = None
    watch.save(update_fields=["session"])
    if session.ticks.exists():
        settle_watch_session(session, session.last_tick_at, rewrite_only=True)
        return
    standing = session.activity is not None and not taken_down(session)
    if moved and standing:
        withdraw_note(session.user, session.activity, session.ap_object_id)
    if moved or not standing:
        TvWatchSession.objects.filter(pk=session.pk).delete()
        return
    TvWatchSession.objects.filter(pk=session.pk, closed_at__isnull=True).update(
        closed_at=timezone.now()
    )


def unsay_runs_about(watch: TvWatch) -> None:
    """Withdraw what an emptied run told about an episode now kept from its readers."""
    for run in _emptied_runs_about(watch):
        if narrower(run.visibility, watch.visibility) != run.visibility:
            withdraw_note(run.user, run.activity, run.ap_object_id)
            TvWatchSession.objects.filter(pk=run.pk).delete()


def withdraw_run_emptied_by(watch: TvWatch, *, forget=False) -> None:
    """Withdraw the note of a run ``watch`` left empty, inside the hour or when ``forget``."""
    if not forget and not within_correction_window(watch):
        return
    if TvWatch.objects.filter(user=watch.user, episode_id=watch.episode_id).exists():
        return
    with transaction.atomic():
        for run in _emptied_runs_about(watch).select_for_update(of=("self",)):
            if forget or within_correction_window(run):
                withdraw_note(run.user, run.activity, run.ap_object_id)
                TvWatchSession.objects.filter(pk=run.pk).delete()


def _emptied_runs_about(watch: TvWatch):
    """The runs left without a tick whose note still says ``watch``'s episode was watched."""
    return TvWatchSession.objects.filter(
        user=watch.user,
        episode_id=watch.episode_id,
        ticks__isnull=True,
        activity__isnull=False,
        activity__deleted_at__isnull=True,
    ).select_related("activity")
