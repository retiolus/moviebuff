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

# How long a run stays open, measured from its last tick rather than its first,
# so an evening is never cut in half however long it goes on. Three hours is
# roughly "the same sitting" and comfortably longer than any episode.
BINGE_WINDOW = datetime.timedelta(hours=3)


def open_watch_session(user, episode, when, *, visibility=None, joining=None, sent=None):
    """Return the run this tick belongs to, opening one if the last has closed.

    Scoped to the series: two series watched the same evening are two runs, and
    the note each raises is about its own.

    An evening is today's: a tick dated another day never joins one, and never
    ends the one that is open. It opens a run of its own, closed from the start
    so that nothing joins it later — ``joining`` is the run an earlier episode of
    the same gesture opened, which the next one of that season and audience
    joins. ``sent`` is whether the tick is news: an evening already published
    the other way — sent, or kept from the member's followers — is not its own.

    Four things end a run. The window shutting, by the clock, is one; a tick landing in another
    season is another, which makes it the start of something rather than more of
    the same — see :func:`_left_the_season_behind`; the audience having moved —
    ``visibility``, or the member's default — since a run is one note and a note
    has one audience;
    and its note having been taken down, since a run its author took down has
    nothing more to say — see :func:`taken_down`.

    Two ticks can arrive at once — a media server marking a season played sends an
    event per episode in the same second, and the workers reading them run side by
    side — so finding the run and opening one are not two moments a member's
    evening can be split across. The row is held while this decides, and where a
    hold is not enough because there is no row yet, the constraint on open runs is
    what settles which of the two writers opened the evening; the other joins it
    rather than publishing a second post about the same sitting.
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
            # Whichever of those it is, the run is over and says so — which is also
            # what frees the place the new one is about to take.
            # Through the queryset: closing a run says nothing new, and a save
            # would rewrite its note — or publish again one its author took down.
            TvWatchSession.objects.filter(pk=session.pk).update(closed_at=when)
            session.closed_at = when
        try:
            # Its subject stands at the episode until the first tick settles it;
            # the row has to name something, and one episode is what a run of one
            # is about.
            with transaction.atomic():
                return TvWatchSession.objects.create(
                    user=user,
                    series=series,
                    episode=episode,
                    last_tick_at=when,
                    visibility=audience,
                )
        except IntegrityError:
            # Somebody opened the evening between the read above and this insert.
            # Theirs is the run this tick belongs to, and the constraint is the
            # only thing that was ever in a position to say so.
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

    A run is an evening spent on one season. Crossing into another ends it: the
    season behind has been said — whole, or as far as the evening got — and the
    episode that crosses is the beginning of something else, not more of the same.
    Carrying on would take the first sentence back, since the subject would climb
    to the series and the note be rewritten from "Finished Season 1" into
    "Watched S01E19–E20, S02E01–E02 of …", leaving the season nobody is told
    about.

    Read off the seasons the run actually holds rather than off its level, so
    that a run stored at the series — one opened before a run stopped crossing —
    keeps whatever it already covers and splits only on a season new to it.
    """
    seasons = set(session.ticks.values_list("episode__season_id", flat=True))
    return bool(seasons) and episode.season_id not in seasons


def _open_run(user, series):
    """Return the member's open run on this series, held against a second writer.

    The hold is what makes the read worth anything: without it two ticks landing
    together read the same run and settle over each other, and the note ends up
    counting whichever of them the database happened to answer second.
    """
    runs = TvWatchSession.objects.filter(user=user, series=series, closed_at__isnull=True)
    return runs.select_for_update().order_by("-last_tick_at").first()


def settle_watch_session(session, when, *, sent=None):
    """Point a run at the nearest thing holding all of it, and let it speak.

    One episode is itself and several within a season are the season, which is
    every run there is: a tick in another season opens a run of its own rather
    than joining this one — see :func:`_left_the_season_behind`. The series is
    kept as the answer for a run that already spans two, which only a run opened
    before that rule can, because a row has to name something.

    Called once the ticks and the standing are both in place, because the note
    it raises or rewrites reads them; ``sent`` is whether the evening is news,
    when it has no note yet (see :func:`~tv.services.run_notes.publish_run`).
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
    publish_run(session, sent=sent)
    return session


def resettle_after_a_tick_went(session_id, episode_id=None, arrived=None) -> None:
    """Put a run's note right after one of its episodes was taken back.

    A run that said "Finished Season 1" has to be able to stop saying it. Called
    once the deletion has committed, because the run has to be counted after the
    row is gone and not before.

    The standing is counted again here rather than left to whoever did the
    deleting. The note reads the standing, so a caller that forgot would leave a
    post saying a season was finished over a shelf that had already dropped back —
    and this only ever runs for a tick that belonged to a run, so it is one
    episode's worth of counting, never a sweep's. ``arrived`` is when that tick
    joined the run, which dates the run if it was the last to.
    """
    session = TvWatchSession.objects.filter(pk=session_id).select_related("user").first()
    if session is None:
        return
    episode = TvEpisode.objects.filter(pk=episode_id).first() if episode_id else None
    if episode is not None:
        recompute_progress(session.user, episode)
    # A media server unmarking a season sends an event per episode, and workers
    # read them side by side. The lock leaves one of them to find the run empty, so
    # the post is withdrawn once, and no settle here saves a row another has deleted.
    with transaction.atomic():
        session = TvWatchSession.objects.select_for_update().filter(pk=session_id).first()
        if session is None:
            return
        if session.ticks.exists():
            settle_watch_session(session, session.last_tick_at)
            return
        # Nothing left in it, so it no longer holds the next tick open. Its post goes
        # by the shelf rule: inside the correction window the whole evening was a
        # slip, and goes with its row; past it what was said was said, and the row is
        # kept, closed, as the one link to that post — for whoever takes it down later.
        standing = session.activity is not None and not taken_down(session)
        if standing and not within_correction_window(session, arrived):
            TvWatchSession.objects.filter(pk=session.pk, closed_at__isnull=True).update(
                closed_at=timezone.now()
            )
            return
        if standing:
            withdraw_note(session.user, session.activity, session.ap_object_id)
        TvWatchSession.objects.filter(pk=session.pk).delete()


def redate_alone(session, when) -> None:
    """Move a run of one episode to the day that episode was really watched.

    Its post is that episode's: rewritten to the new day rather than left behind
    beside a second post saying the same thing. Closed, since an evening is today's.
    """
    session.last_tick_at = when
    if session.closed_at is None:
        session.closed_at = timezone.now()
    session.save(update_fields=["last_tick_at", "closed_at"])
    publish_run(session)


def leave_watch_session(watch):
    """Take a viewing out of its run, and settle what is left of the run.

    A member who grades or reviews an episode has said something about that
    episode. It leaves the run so it can carry a note of its own, answerable on
    its own, and the run's note is rewritten without it. A run left with nothing
    keeps its note where it was published, and is kept itself, closed, so that
    the note can be found again: see :func:`unsay_runs_about`. Unless the tick
    left because it is for somebody else now — then the note told its old
    audience about an episode they may no longer read, and is withdrawn.
    """
    session = watch.session
    if session is None:
        return
    # Kept from some of the run's readers: they were told of an episode they may
    # no longer read. Opened wider, the run's note is still true for its own.
    moved = narrower(session.visibility, watch.visibility) != session.visibility
    watch.session = None
    watch.save(update_fields=["session"])
    if session.ticks.exists():
        settle_watch_session(session, session.last_tick_at)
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
    """Withdraw what an emptied run told about an episode now kept from its readers.

    A run left by its last tick for a grade keeps its note — it is still true —
    and so still says the episode was watched, to whoever the run was for. Once
    the episode is narrower than that, the note says it to people it is no
    longer for.
    """
    for run in _emptied_runs_about(watch):
        if narrower(run.visibility, watch.visibility) != run.visibility:
            withdraw_note(run.user, run.activity, run.ap_object_id)
            TvWatchSession.objects.filter(pk=run.pk).delete()


def withdraw_run_emptied_by(watch: TvWatch) -> None:
    """Withdraw what an emptied run told about an episode taken back inside the window.

    A grade takes a tick out of its run and leaves the run's note standing, because
    it is still true. It stops being true when that viewing is destroyed, and while
    the run is young that is the same slip as taking back a tick still inside it.
    Another viewing of the episode keeps the sentence true, so it stays.

    An old viewing cannot have sat in a young run, which spares a sweep over a long
    series a query per row. The run is locked before its activity, as
    :func:`resettle_after_a_tick_went` does, so the two neither deadlock nor both
    send a ``Delete``.
    """
    if not within_correction_window(watch):
        return
    if TvWatch.objects.filter(user=watch.user, episode_id=watch.episode_id).exists():
        return
    with transaction.atomic():
        for run in _emptied_runs_about(watch).select_for_update(of=("self",)):
            if within_correction_window(run):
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
