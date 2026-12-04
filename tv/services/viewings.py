"""Marking a subject watched, a binge at a time."""

from __future__ import annotations

from django.db import transaction
from django.utils import timezone

from moviebuff.time_zones import active_zone_name
from moviebuff.viewing_dates import NEWEST_FIRST, Precision, date_of, redated, start_of
from moviebuff.viewings import (
    SOURCE_MANUAL,
    given_grade,
    grade_of,
    graded_at,
    logging_horizon,
    review_written,
)
from moviebuff.visibility import default_for

from ..airing import episode_out, season_started
from ..models import TvEpisode, TvProgress, TvSeason, TvWatch, subject_field
from ..selectors import logged_watch, released_episodes_under
from .completion import carry_completion_up, finish_already_said
from .notes import said
from .progress import (
    already_tracked,
    recompute_progress,
    set_progress,
    take_back_giving_up,
)
from .publishing import evening_sent, watch_written, watches_rewritten
from .removals import untick_episodes
from .runs import (
    BINGE_WINDOW,
    leave_watch_session,
    open_watch_session,
    redate_alone,
    settle_watch_session,
)
from .sweeps import carry_the_sweep, record_the_sweep, restamp_the_sweep
from .watchlist import clear_watchlist_after


def quick_watch(user, subject):
    """Log a viewing of ``subject`` dated now, unless the member has one already.

    On a season or series it ticks every episode that has aired; an unaired one is never ticked.
    """
    field = subject_field(subject)
    entry = TvWatch.objects.filter(user=user, **{field: subject}).order_by(*NEWEST_FIRST).first()
    if entry is not None:
        return entry
    watched_date = timezone.now()
    if isinstance(subject, TvEpisode):
        # One at a time is a run: one note between them all (:class:`~tv.models.TvWatchSession`).
        with transaction.atomic():
            entry = tick_in_a_run(user, subject, watched_date, sent=True)
            settle_watch_session(entry.session, watched_date, sent=True)
        clear_watchlist_after(entry)
        return entry
    ticked = _tick_episodes(user, released_episodes_under(subject), watched_date)
    # Settled before the viewing is written, as in :func:`set_watched`: its note reads the standing.
    take_back_giving_up(user, subject, dated=watched_date)
    recompute_progress(user, subject)
    entry = TvWatch(
        user=user,
        watched_date=watched_date,
        visibility=default_for(user),
        **{field: subject},
    )
    entry.save()
    watch_written(entry, was=None, sent=True, picked=ticked)
    # What it ticked is the viewing's: narrowing it later takes those episodes with it.
    record_the_sweep(user, entry, ticked)
    watches_rewritten(carry_completion_up(user, subject))
    clear_watchlist_after(entry)
    return entry


def tick_in_a_run(
    user,
    episode,
    when,
    *,
    visibility=None,
    source=SOURCE_MANUAL,
    source_ref="",
    joining=None,
    sent=None,
) -> TvWatch:
    """Log one episode inside the run it belongs to, leaving the run to be settled.

    The caller holds the transaction: releasing the run's lock early lets a second tick in.
    """
    session = open_watch_session(
        user, episode, when, visibility=visibility, joining=joining, sent=sent
    )
    entry = TvWatch.objects.create(
        user=user,
        episode=episode,
        watched_date=when,
        session=session,
        source=source,
        source_ref=source_ref,
        visibility=session.visibility,
    )
    take_back_giving_up(user, episode, dated=when)
    recompute_progress(user, episode)
    watches_rewritten(carry_completion_up(user, episode))
    return entry


def has_aired(subject) -> bool:
    """Whether the catalogue says this has come out yet; see :mod:`tv.airing`.

    A series without a date counts as out.
    """
    today = timezone.localdate()
    if isinstance(subject, TvEpisode):
        return episode_out(subject, today)
    if isinstance(subject, TvSeason):
        return season_started(subject, today)
    return subject.first_air_date is None or subject.first_air_date <= today


def may_be_logged(subject) -> bool:
    """Whether ``subject`` may be logged by name; see :func:`moviebuff.viewings.logging_horizon`.

    Only an episode, before it airs: a season or a series is ticked through episodes already aired.
    """
    if not isinstance(subject, TvEpisode) or subject.air_date is None:
        return has_aired(subject)
    return subject.air_date <= logging_horizon()


def set_watched(
    user,
    subject,
    *,
    episodes_watched=(),
    episodes_unwatched=(),
    watched_date=None,
    watched_precision=Precision.DAY,
    watched_zone="",
    rating=None,
    review="",
    spoiler=False,
    language="",
    fill_only=False,
    visibility=None,
    source=SOURCE_MANUAL,
    sent=True,
    forget=False,
    quiet=False,
):
    """Mark ``subject`` watched: one viewing posts, its picked episodes tick off quietly.

    ``fill_only`` keeps what the member wrote; ``forget`` takes cleared episodes' posts down.
    """
    if watched_precision == Precision.UNKNOWN:
        watched_date = None
    elif watched_date is None:
        watched_date, watched_precision = timezone.now(), Precision.DAY
    # The member's choice goes for everything the viewing writes: an "only me" season has no public
    # ticks.
    held = logged_watch(subject, user)
    chosen = visibility or (held.visibility if held is not None else default_for(user))
    # Before anything is ticked: what this gesture finishes, it did not grade afterwards.
    finished_before = not fill_only and finish_already_said(user, subject, chosen)
    was = date_of(held) if held is not None else None
    watched_zone = watched_zone or active_zone_name()
    ticked = _tick_episodes(
        user,
        episodes_watched,
        watched_date,
        source=source,
        visibility=chosen,
        precision=watched_precision,
        zone=watched_zone,
    )
    untick_episodes(user, episodes_unwatched, forget=forget)
    # Settled before the viewing is written: its note reads the standing, so a season still airing
    # says "as far as I have got". An episode carries no standing.
    if not fill_only or episodes_watched:
        dropped_by = _day_alone(watched_date) if fill_only else watched_date
        take_back_giving_up(user, subject, dated=dropped_by)
    if not isinstance(subject, TvEpisode):
        recompute_progress(user, subject)
        nothing_to_pick = not episodes_watched and not episodes_unwatched
        if nothing_to_pick and not already_tracked(user, subject):
            # Nothing was offered, so nothing could be counted: take them at their word. Never
            # answer a member who cleared every box offered with "watched".
            set_progress(user, subject, TvProgress.WATCHED, visibility=chosen, source=source)
    watch = _upsert_subject_watch(
        user,
        subject,
        watched_date,
        watched_precision,
        rating,
        review,
        zone=watched_zone,
        spoiler=spoiler,
        language=language,
        fill_only=fill_only,
        visibility=visibility,
        sweeping=episodes_watched,
        finished_before=finished_before,
        source=source,
        sent=sent,
        quiet=quiet,
    )
    record_the_sweep(user, watch, episodes_watched)
    restamp_the_sweep(user, watch)
    watches_rewritten(carry_completion_up(user, subject), quiet=quiet)
    # Never for an import, which only fills in.
    if not fill_only and (ticked or redated(was, date_of(watch))):
        clear_watchlist_after(watch)
    return watch


def step_out_of_its_evening(watch: TvWatch, before) -> bool | None:
    """Take a viewing ticked in a run out of it, if it does not belong, once it is written.

    It leaves for its own audience or another day. Returns whether the run's post was sent.
    """
    session = watch.session
    if session is None:
        return None
    moved_day = before is not None and (before[2], before[5]) != (
        watch.watched_date,
        watch.watched_precision,
    )
    if not speaks_on_its_own(watch):
        if not moved_day or _same_evening(watch, session):
            return None
        # An evening is dated to the day; a month, a year or no date is the episode's own post.
        if watch.watched_precision == Precision.DAY and session.ticks.count() == 1:
            redate_alone(session, watch.watched_date)
            return None
    sent = evening_sent(session)
    leave_watch_session(watch)
    return sent


def _same_evening(watch: TvWatch, session) -> bool:
    """Whether ``watch``'s new date still falls inside the evening it was ticked in."""
    if watch.watched_date is None or watch.watched_precision != Precision.DAY:
        return False
    day = watch.watched_day
    if day != timezone.localdate(session.last_tick_at):
        return False
    return day != timezone.localdate() or (
        abs(watch.watched_date - session.last_tick_at) < BINGE_WINDOW
    )


def _day_alone(moment):
    """The start of ``moment``'s day: a source gives a day, never the hour a drop is weighed by."""
    return start_of(timezone.localdate(moment), Precision.DAY) if moment else None


def speaks_on_its_own(watch: TvWatch) -> bool:
    """Whether a viewing ticked in a run has an audience other than the run's note's."""
    return watch.session_id is not None and watch.visibility != watch.session.visibility


def tick_episodes(
    user, episodes, watched_date=None, watched_precision=Precision.DAY, *, source=SOURCE_MANUAL
):
    """Record that these episodes were seen, without a note for each, and return the new.

    :func:`set_watched` on the leaves alone, for a member who stopped part-way.
    """
    episodes = list(episodes)
    ticked = []
    # Every season they touched, not just the first: a run across two would leave the second with no
    # standing.
    for season in TvSeason.objects.filter(pk__in={episode.season_id for episode in episodes}):
        held = logged_watch(season, user)
        dated = watched_date or (None if watched_precision == Precision.UNKNOWN else timezone.now())
        new = _tick_episodes(
            user,
            [episode for episode in episodes if episode.season_id == season.pk],
            dated,
            source=source,
            visibility=held.visibility if held is not None else None,
            precision=watched_precision,
        )
        if new:
            take_back_giving_up(user, season, dated=_day_alone(dated))
        recompute_progress(user, season)
        watches_rewritten(carry_completion_up(user, season), quiet=True)
        ticked += new
    return ticked


def _tick_episodes(
    user,
    episodes,
    watched_date,
    *,
    source=SOURCE_MANUAL,
    visibility=None,
    precision=Precision.DAY,
    zone="",
):
    """Ensure a plain viewing exists for each episode, without a note each.

    One ``bulk_create``. The source is carried down, not the reference: it is unique per member.
    """
    episodes = list(episodes)
    if not episodes:
        return []
    already = set(
        TvWatch.objects.filter(user=user, episode__in=episodes).values_list("episode_id", flat=True)
    )
    missing = [
        TvWatch(
            user=user,
            episode=episode,
            watched_date=watched_date,
            watched_precision=precision,
            watched_zone=zone or active_zone_name(),
            source=source,
            visibility=visibility or default_for(user),
        )
        for episode in episodes
        if episode.pk not in already
    ]
    if missing:
        TvWatch.objects.bulk_create(missing)
    return [watch.episode for watch in missing]


def _upsert_subject_watch(
    user,
    subject,
    watched_date,
    watched_precision,
    rating,
    review,
    *,
    zone,
    spoiler=False,
    language="",
    fill_only=False,
    visibility=None,
    sweeping=(),
    finished_before=False,
    source=SOURCE_MANUAL,
    sent=True,
    quiet=False,
):
    """Create or update the one viewing that federates on a subject's behalf.

    ``visibility`` is the member's choice, else their default; an existing viewing keeps its own.
    """
    field = subject_field(subject)
    entry = logged_watch(subject, user)
    if entry is None:
        entry = TvWatch(user=user, visibility=default_for(user), source=source, **{field: subject})
    given = given_grade(entry)
    if fill_only and entry.pk:
        # Only the gaps: an existing viewing keeps its date, grade and words; a review brings its
        # spoiler warning and language.
        before = said(entry)
        entry.rating = entry.rating if entry.rating is not None else rating
        if not entry.review and review:
            entry.review = review
            entry.spoiler = bool(spoiler)
            entry.language = language
        entry.graded_at = graded_at(grade_of(entry), given, imported=quiet)
        entry.save()
        watch_written(
            entry,
            was=before,
            sent=sent,
            picked=sweeping,
            finished_before=finished_before,
            quiet=quiet,
        )
        return entry
    before = said(entry) if entry.pk else None
    was = date_of(entry) if entry.pk else None
    entry.watched_date = watched_date
    entry.watched_precision = watched_precision
    entry.watched_zone = zone
    entry.rating = rating
    entry.review = review or ""
    entry.spoiler = bool(spoiler and entry.review)
    entry.language = language if entry.review else ""
    entry.graded_at = graded_at(grade_of(entry), given, imported=quiet)
    if visibility:
        entry.visibility = visibility
    entry.save()
    left = step_out_of_its_evening(entry, before)
    if left is not None:
        sent = left
    watch_written(
        entry,
        was=before,
        sent=sent,
        picked=sweeping,
        finished_before=finished_before,
        news=not fill_only and review_written(entry.review, before),
        quiet=quiet,
    )
    watches_rewritten(carry_the_sweep(user, entry, was))
    return entry
