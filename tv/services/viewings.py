"""Marking a subject watched, a binge at a time."""

from __future__ import annotations

from django.db import transaction
from django.utils import timezone

from moviebuff.viewing_dates import NEWEST_FIRST, Precision
from moviebuff.viewings import SOURCE_MANUAL, grade_holder
from moviebuff.visibility import default_for

from ..models import TvEpisode, TvProgress, TvSeason, TvShow, TvWatch, subject_field
from ..selectors import released_episodes_under
from .completion import carry_completion_up, finish_already_said
from .notes import review_written, said
from .progress import (
    already_tracked,
    recompute_progress,
    recount_around_what_was_typed,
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


def quick_watch(user, subject, *, source=SOURCE_MANUAL, source_ref="", sent=True):
    """Log a viewing of ``subject`` dated now, unless the member has one already.

    The fast path for ticking off an episode. Like the movie page's one-tap viewing,
    it does not stack a second row on a subject already logged — the log form is
    where a rewatch or an edit goes.

    Aimed at a season or a series it carries down too, ticking every episode that
    has come out, because saying "I watched this season" while leaving its
    episodes unticked would leave the progress underneath contradicting the
    standing above it. What has not aired is never ticked: an episode still to
    come is not one anybody has seen.

    Where the viewing came from is stamped on whatever this creates, so that a
    media server sending the same event twice — and they all do, whenever a
    delivery looks to them like it failed — lands on the row it already wrote
    instead of beside it. A viewing made here by hand carries no reference at
    all, which is what leaves a rewatch free to repeat. Nothing is stamped on a
    viewing that was already there: that one was somebody's own gesture, and an
    event arriving afterwards does not get to claim it. ``sent`` is whether what it
    publishes is news to the member's followers.
    """
    field = subject_field(subject)
    entry = TvWatch.objects.filter(user=user, **{field: subject}).order_by(*NEWEST_FIRST).first()
    if entry is not None:
        return entry
    watched_date = timezone.now()
    if isinstance(subject, TvEpisode):
        # One at a time is a run, and a run raises one note between them all —
        # see :class:`~tv.models.TvWatchSession`.
        with transaction.atomic():
            entry = tick_in_a_run(
                user,
                subject,
                watched_date,
                source=source,
                source_ref=source_ref,
                sent=sent,
            )
            settle_watch_session(entry.session, watched_date, sent=sent)
        return entry
    ticked = _tick_episodes(user, released_episodes_under(subject), watched_date, source=source)
    # Settled before the viewing is written, as :func:`set_watched` does: its
    # note reads the standing to say whether the season was finished.
    take_back_giving_up(user, subject, dated=watched_date)
    recompute_progress(user, subject)
    entry = TvWatch(
        user=user,
        watched_date=watched_date,
        source=source,
        source_ref=source_ref,
        visibility=default_for(user),
        **{field: subject},
    )
    entry.save()
    watch_written(entry, was=None, sent=sent, picked=ticked)
    # What it ticked is the viewing's, as a picker's is: narrowing it later
    # takes those episodes with it, and none ticked before it.
    record_the_sweep(user, entry, ticked)
    watches_rewritten(carry_completion_up(user, subject))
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

    The standing is counted here, before the run is settled, because the note the
    run raises reads it. The caller holds the transaction: the hold
    :func:`~tv.services.runs.open_watch_session` takes on the run lasts as long as it and no longer,
    and ending it before the run is settled would let a second tick in at exactly
    the moment the count is being read.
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
    """Whether the catalogue says this has come out yet.

    A date ahead of today means it has not: nobody has seen next month's episode,
    so no page may offer to mark it, and no POST from a page left open overnight
    may log it either. A missing date counts as out — the catalogue lists the
    thing without saying when, and refusing on an absence would lock members out
    of everything TMDB happens to date badly.

    Read on all three levels, because the sentence is the same one: a season or a
    series that has not started is no more watchable than an episode still to air.
    Only the subject's own date is read, never its children's — a series that
    premiered years ago is out, whatever it has coming next month.
    """
    aired_on = subject.first_air_date if isinstance(subject, TvShow) else subject.air_date
    return aired_on is None or aired_on <= timezone.localdate()


def set_watched(
    user,
    subject,
    *,
    episodes_watched=(),
    episodes_unwatched=(),
    watched_date=None,
    watched_precision=Precision.DAY,
    rating=None,
    review="",
    spoiler=False,
    fill_only=False,
    visibility=None,
    source=SOURCE_MANUAL,
    sent=True,
):
    """Mark ``subject`` watched: one viewing federates, its episodes tick off quietly.

    The movie shape carried up the tree. The subject-level :class:`TvWatch` is the
    single viewing that leaves this server — the analogue of a film's ``Watched``,
    holding the date, the grade and the review — while the episodes under it are
    ticked off without a note each. A season binged in one sitting travels as one
    activity, not one per episode; progress still reads from the episode rows, so
    it fills in all the same.

    ``episodes_watched`` are the leaves to tick; ``episodes_unwatched`` are the ones
    a re-open of the picker cleared, whose plain ticks are dropped (a viewing a
    member graded or reviewed on its own is kept). The caller resolves those lists —
    it is the one that ingests a season's episodes — so this stays pure database
    work. Setting the shelf to watched rides along silently: the viewing is already
    the note that says it.

    ``fill_only`` is what an import asks for: fill in what the member has not
    recorded and touch nothing they have. A grade already given is kept over the
    one arriving, a review already written is kept over the one arriving, the date
    already on the viewing stands, and a shelf they set by hand is left where they
    put it. What somebody typed here outranks what a file from elsewhere says
    about them, and an import that could overwrite it would be a reason not to run
    one.
    """
    if watched_precision == Precision.UNKNOWN:
        watched_date = None
    elif watched_date is None:
        watched_date, watched_precision = timezone.now(), Precision.DAY
    # What the member chose for the viewing goes for everything the viewing writes:
    # episodes ticked under an "only me" season are not public ticks.
    held = subject_watch(user, subject)
    chosen = visibility or (held.visibility if held is not None else default_for(user))
    # Before anything is ticked: what this gesture finishes, it did not grade afterwards.
    finished_before = not fill_only and finish_already_said(user, subject, chosen)
    _tick_episodes(
        user,
        episodes_watched,
        watched_date,
        source=source,
        visibility=chosen,
        precision=watched_precision,
    )
    untick_episodes(user, episodes_unwatched)
    # The standing is settled before the viewing is written, not after, because the
    # note the viewing raises reads it: a season still coming out travels as "as
    # far as I have got" rather than as "finished", and it can only say so if the
    # count has already been taken. An episode carries no standing in the
    # interface — its viewing is the whole entry — and a member who has already put this
    # somewhere themselves is left there when this is only filling in.
    if not fill_only:
        take_back_giving_up(user, subject, dated=watched_date)
    if not isinstance(subject, TvEpisode):
        if fill_only:
            recount_around_what_was_typed(user, subject)
        else:
            recompute_progress(user, subject)
        nothing_to_pick = not episodes_watched and not episodes_unwatched
        if nothing_to_pick and not already_tracked(user, subject):
            # Nothing was offered, so nothing could be counted: a list that named
            # no episodes, or a series whose seasons the catalogue has never
            # opened. Take them at their word. What this must NOT do is answer a
            # member who was offered the boxes and cleared every one of them —
            # that is them saying they have not seen it, and it used to be met
            # with "watched", declared over nothing at all.
            set_progress(user, subject, TvProgress.WATCHED, visibility=chosen, source=source)
    watch = _upsert_subject_watch(
        user,
        subject,
        watched_date,
        watched_precision,
        rating,
        review,
        spoiler=spoiler,
        fill_only=fill_only,
        visibility=visibility,
        sweeping=episodes_watched,
        finished_before=finished_before,
        source=source,
        sent=sent,
    )
    record_the_sweep(user, watch, episodes_watched)
    restamp_the_sweep(user, watch, fill_only=fill_only)
    if not fill_only:
        # Not for an import: it promised the date already on a viewing stands.
        watches_rewritten(carry_completion_up(user, subject))
    return watch


def step_out_of_its_evening(watch: TvWatch, before) -> bool | None:
    """Take a viewing ticked in a run out of it, now that it is written, if it no longer belongs.

    ``before`` is what it said before (:func:`~tv.services.notes.said`). It leaves
    for an audience of its own (:func:`speaks_on_its_own`), or for another day: an
    evening is one day's — today's, three hours from its last episode at most — and
    an episode moved anywhere else was watched some other time. The only episode
    of its run takes the run along instead, whose post was always its own.

    Returns whether the run's post was sent, which the post of its own follows, or
    ``None`` when it stays.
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
        # An evening is dated to the day; a month, a year or no date at all is the
        # episode's own to say, in a post of its own.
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
    day = timezone.localdate(watch.watched_date)
    if day != timezone.localdate(session.last_tick_at):
        return False
    return day != timezone.localdate() or (
        abs(watch.watched_date - session.last_tick_at) < BINGE_WINDOW
    )


def speaks_on_its_own(watch: TvWatch) -> bool:
    """Whether a viewing ticked in a run is now for somebody the run's note is not for.

    An audience of its own takes it out of the run, so it carries a note of its
    own rather than riding in one addressed to somebody else. A grade or a review
    does not: the episode was still watched that evening, and what the member
    thought of it is a post of its own beside the run's.
    """
    return watch.session_id is not None and watch.visibility != watch.session.visibility


def tick_episodes(user, episodes, watched_date=None, watched_precision=Precision.DAY):
    """Record that these episodes were seen, without a note for each, and return the new.

    What :func:`set_watched` does to the leaves under a subject, on its own — for
    a member who stopped a series part-way and whose progress is worth keeping
    even though nothing about the series as a whole is being marked. Their
    standing on the show follows from those ticks, so it is counted again here, as
    far as they have not typed one. A season they already keep a viewing of has said
    who it is for, and that goes for these too.
    """
    episodes = list(episodes)
    ticked = []
    # Every season they touched, not just the first one's: a list naming a run
    # across two seasons left the second with no standing at all.
    for season in TvSeason.objects.filter(pk__in={episode.season_id for episode in episodes}):
        held = subject_watch(user, season)
        ticked += _tick_episodes(
            user,
            [episode for episode in episodes if episode.season_id == season.pk],
            watched_date or (None if watched_precision == Precision.UNKNOWN else timezone.now()),
            visibility=held.visibility if held is not None else None,
            precision=watched_precision,
        )
        recount_around_what_was_typed(user, season)
    return ticked


def _tick_episodes(
    user, episodes, watched_date, *, source=SOURCE_MANUAL, visibility=None, precision=Precision.DAY
):
    """Ensure a plain viewing exists for each episode, without a note each.

    One ``bulk_create`` and nothing published: a hundred episodes ticked at once
    raise no hundred activities. An episode already logged
    is left alone rather than stacked, the way :func:`quick_watch` treats one.

    Where the viewing above came from is carried down, so that a member's history
    says a media server wrote these rather than claiming they typed them, and so
    that whatever wrote them can find them again to take them back. The reference
    is not carried with it: that names one item on the far side, one viewing of
    it, and it is unique per member — twenty episodes cannot share the string
    that makes a replayed event land on the row it already wrote.

    Returns the episodes it ticked: the others were somebody's gesture already.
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
            source=source,
            visibility=visibility or default_for(user),
        )
        for episode in episodes
        if episode.pk not in already
    ]
    if missing:
        TvWatch.objects.bulk_create(missing)
    return [watch.episode for watch in missing]


def subject_watch(user, subject):
    """Return the viewing that speaks for a subject: the one holding its grade."""
    return grade_holder(TvWatch.objects.filter(user=user, **{subject_field(subject): subject}))


def _upsert_subject_watch(
    user,
    subject,
    watched_date,
    watched_precision,
    rating,
    review,
    *,
    spoiler=False,
    fill_only=False,
    visibility=None,
    sweeping=(),
    finished_before=False,
    source=SOURCE_MANUAL,
    sent=True,
):
    """Create or update the one viewing that federates on a subject's behalf.

    ``visibility`` is what the member chose, if they chose; a new viewing that
    names none takes their default, and an existing one keeps its own.
    ``sweeping`` are the episodes ticked in its picker, which its note names;
    ``finished_before`` is whether the subject was already watched, which makes
    a grade or words given now a rating or a review of it.
    """
    field = subject_field(subject)
    entry = subject_watch(user, subject)
    if entry is None:
        entry = TvWatch(user=user, visibility=default_for(user), source=source, **{field: subject})
    if fill_only and entry.pk:
        # Only the gaps. A viewing the member already has keeps its date, and
        # keeps whatever they graded or wrote about it. A review that fills one
        # brings its spoiler warning with it: the warning is about those words.
        before = said(entry)
        entry.rating = entry.rating if entry.rating is not None else rating
        if not entry.review and review:
            entry.review = review
            entry.spoiler = bool(spoiler)
        entry.save()
        watch_written(
            entry,
            was=before,
            sent=sent,
            picked=sweeping,
            finished_before=finished_before,
            filling_in=True,
        )
        return entry
    before = said(entry) if entry.pk else None
    was = (entry.watched_date, entry.watched_precision) if entry.pk else None
    entry.watched_date = watched_date
    entry.watched_precision = watched_precision
    entry.rating = rating
    entry.review = review or ""
    entry.spoiler = bool(spoiler and entry.review)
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
        filling_in=fill_only,
        review_news=not fill_only and review_written(entry.review, before),
    )
    watches_rewritten(carry_the_sweep(user, entry, was))
    return entry
