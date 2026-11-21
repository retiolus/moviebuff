"""Taking viewings back, and remembering what was taken back."""

from __future__ import annotations

from django.db import transaction

from moviebuff.shelf_rows import retract

from ..models import TvEpisode, TvSeason, TvShow, TvWatch, TvWatchRemoval, subject_field
from .progress import clear_progress, recompute_progress
from .publishing import ticks_destroyed, watch_taken_back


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
    """Take one viewing back by the shelf rule, and remember it was taken back.

    See :func:`moviebuff.shelf_rows.retract`: a slip of the last hour is destroyed
    with its note, an older one stops counting and keeps its note published, unless
    ``forget`` asks for the note to go anyway.
    """
    with transaction.atomic():
        remember_taken_back([watch])
        watch_taken_back(watch, destroyed=retract(watch, forget=forget))


def _forget(watches) -> None:
    """Destroy these plain ticks, remembering each was taken back."""
    with transaction.atomic():
        gone = list(watches.select_related("user", "activity", "session"))
        remember_taken_back(gone)
        watches.filter(pk__in=[watch.pk for watch in gone]).delete()
        ticks_destroyed(gone)


def unmark_watched(user, subject, *, forget=False):
    """Retract ``subject`` from watched, by the rule every shelf here obeys.

    Taking back "watched" at the level that published it stops the viewing
    counting anywhere — the progress bar, the roll-up, the averages — and the
    plain episode ticks under it go too, except a viewing a member graded or
    reviewed on its own, which was deliberate and not part of the sweep.
    The shelf standing is cleared with it. Clearing a child instead never lands
    here: that only drops a silent tick, so the parent's note is left untouched.

    What becomes of the note is :func:`moviebuff.shelf_rows.retract`'s to decide,
    as it is for the two shelves: a viewing of the last hour is a slip and takes
    its note down with it, an older one is marked, keeps its note published and
    tells the peers the subject has left the watched shelf. ``forget`` is the
    member asking for the note to go anyway.
    """
    field = subject_field(subject)
    for watch in TvWatch.objects.filter(user=user, **{field: subject}):
        remove_viewing(watch, forget=forget)
    _clear_bare_ticks_under(user, subject)
    if not isinstance(subject, TvEpisode):
        # Their own word goes first, because they are the one taking it back;
        # then what survived the sweep is counted again. A season whose episode
        # three they graded on its own keeps that viewing, so it lands on
        # "watching" with one seen rather than on nothing at all.
        clear_progress(user, subject, forget=forget)
    recompute_progress(user, subject)


def untickable(user, episodes):
    """The ticks a picker clearing these episodes takes back: the plain ones."""
    return TvWatch.objects.filter(user=user, episode__in=episodes, rating__isnull=True, review="")


def untick_episodes(user, episodes):
    """Drop the plain ticks for these episodes, keeping any graded or reviewed."""
    episodes = list(episodes)
    if not episodes:
        return
    _forget(untickable(user, episodes))


def _bare_ticks_under(user, subject):
    """The plain episode ticks below a show or a season, and none of the deliberate ones.

    A tick that published a note of its own is not part of any sweep, whatever it
    carries: somebody logged that episode and it said so on every server holding
    it. Dropping one fires a ``Delete`` for a post the member made themselves —
    and taking a season out of "watched" is not them unsaying that they watched
    episode one.
    """
    watches = TvWatch.objects.filter(
        user=user, rating__isnull=True, review="", activity__isnull=True
    )
    if isinstance(subject, TvShow):
        return watches.filter(episode__season__show=subject)
    if isinstance(subject, TvSeason):
        return watches.filter(episode__season=subject)
    return TvWatch.objects.none()


def _clear_bare_ticks_under(user, subject):
    """Drop every plain episode tick below a show or a season."""
    _forget(_bare_ticks_under(user, subject))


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
    _forget(_bare_ticks_under(user, subject).filter(source=source, source_ref=""))
