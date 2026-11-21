"""Marking a subject watched, a binge at a time."""

from __future__ import annotations

from django.db import transaction
from django.utils import timezone

from moviebuff.shelf_rows import retract
from moviebuff.viewing_dates import NEWEST_FIRST, Precision
from moviebuff.viewings import SOURCE_MANUAL
from moviebuff.visibility import default_for

from ..models import TvEpisode, TvProgress, TvSeason, TvShow, TvWatch, subject_field
from .completion import carry_completion_up, finish_already_said
from .progress import (
    _already_tracked,
    _take_back_giving_up,
    clear_progress,
    recompute_progress,
    recount_around_what_was_typed,
    set_progress,
)
from .runs import leave_watch_session, open_watch_session, settle_watch_session
from .sweeps import _record_the_sweep, carry_the_sweep, restamp_the_sweep


def quick_watch(user, subject, *, source=SOURCE_MANUAL, source_ref=""):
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
    event arriving afterwards does not get to claim it.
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
            entry = _tick_in_a_run(
                user, subject, watched_date, source=source, source_ref=source_ref
            )
            settle_watch_session(entry.session, watched_date)
        return entry
    ticked = _tick_episodes(user, released_episodes_under(subject), watched_date, source=source)
    # Settled before the viewing is written, as :func:`set_watched` does: its
    # note reads the standing to say whether the season was finished.
    _take_back_giving_up(user, subject)
    recompute_progress(user, subject)
    entry = TvWatch(
        user=user,
        watched_date=watched_date,
        source=source,
        source_ref=source_ref,
        visibility=default_for(user),
        **{field: subject},
    )
    entry.sweeping = ticked
    entry.save()
    # What it ticked is the viewing's, as a picker's is: narrowing it later
    # takes those episodes with it, and none ticked before it.
    _record_the_sweep(user, entry, ticked)
    carry_completion_up(user, subject)
    return entry


def catch_up(user, episodes, *, watched_date, visibility=None):
    """Tick off what aired since a show or a season was marked watched, as one evening.

    Each episode joins a run the way a tick on the season page does, so the
    evening raises one note naming them, not one each; the runs are settled once
    the last of their episodes is in, rather than rewritten tick by tick. Episodes
    of two seasons are two runs: the first is closed when the second opens, and is
    settled as it stands then, closed.
    """
    current = None
    with transaction.atomic():
        for episode in sorted(episodes, key=lambda e: (e.season.season_number, e.episode_number)):
            if TvWatch.objects.filter(user=user, episode=episode).exists():
                continue
            entry = _tick_in_a_run(user, episode, watched_date, visibility=visibility)
            if current is not None and entry.session_id != current.pk:
                # Opening the new run closed this one in the database, behind the
                # copy held here; settling the copy as it was would reopen it.
                current.refresh_from_db(fields=["closed_at"])
                settle_watch_session(current, watched_date)
            current = entry.session
        if current is not None:
            settle_watch_session(current, watched_date)


def _tick_in_a_run(
    user, episode, when, *, visibility=None, source=SOURCE_MANUAL, source_ref=""
) -> TvWatch:
    """Log one episode inside the run it belongs to, leaving the run to be settled.

    The standing is counted here, before the run is settled, because the note the
    run raises reads it. The caller holds the transaction: the hold
    :func:`open_watch_session` takes on the run lasts as long as it and no longer,
    and ending it before the run is settled would let a second tick in at exactly
    the moment the count is being read.
    """
    session = open_watch_session(user, episode, when, visibility=visibility)
    entry = TvWatch.objects.create(
        user=user,
        episode=episode,
        watched_date=when,
        session=session,
        source=source,
        source_ref=source_ref,
        visibility=session.visibility,
    )
    _take_back_giving_up(user, episode)
    recompute_progress(user, episode)
    carry_completion_up(user, episode)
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


def released_episodes_under(subject):
    """Every episode of a container that has come out, in airing order.

    What a viewing logged at the season or the series level ticks off underneath it. An
    episode with no air date counts as out — the catalogue lists it, so somebody
    could have seen it — while one dated ahead of today never does.
    """
    today = timezone.localdate()
    if isinstance(subject, TvSeason):
        episodes = TvEpisode.objects.filter(season=subject)
    elif isinstance(subject, TvShow):
        episodes = TvEpisode.objects.filter(season__show=subject)
    else:
        return []
    return list(episodes.exclude(air_date__gt=today))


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
    held = _subject_watch(user, subject)
    chosen = visibility or (held.visibility if held is not None else default_for(user))
    # Before anything is ticked: what this gesture finishes, it did not grade afterwards.
    finished_before = not fill_only and finish_already_said(user, subject, chosen)
    _tick_episodes(
        user, episodes_watched, watched_date, visibility=chosen, precision=watched_precision
    )
    _untick_episodes(user, episodes_unwatched)
    # The standing is settled before the viewing is written, not after, because the
    # note the viewing raises reads it: a season still coming out travels as "as
    # far as I have got" rather than as "finished", and it can only say so if the
    # count has already been taken. An episode carries no standing in the
    # interface — its viewing is the whole entry — and a member who has already put this
    # somewhere themselves is left there when this is only filling in.
    if not isinstance(subject, TvEpisode):
        if fill_only:
            recount_around_what_was_typed(user, subject)
        else:
            _take_back_giving_up(user, subject)
            recompute_progress(user, subject)
        nothing_to_pick = not episodes_watched and not episodes_unwatched
        if nothing_to_pick and not _already_tracked(user, subject):
            # Nothing was offered, so nothing could be counted: a list that named
            # no episodes, or a series whose seasons the catalogue has never
            # opened. Take them at their word. What this must NOT do is answer a
            # member who was offered the boxes and cleared every one of them —
            # that is them saying they have not seen it, and it used to be met
            # with "watched", declared over nothing at all.
            set_progress(user, subject, TvProgress.WATCHED, visibility=chosen)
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
    )
    _record_the_sweep(user, watch, episodes_watched)
    restamp_the_sweep(user, watch, fill_only=fill_only)
    if isinstance(subject, TvEpisode) and speaks_on_its_own(watch):
        # Said here rather than in the view: the pencil on an episode row, the
        # log form and an import all arrive through this function, and only one
        # of them used to take the episode out of the run it was ticked in — so
        # the run went on counting it while it published a note of its own, and
        # the same episode was announced twice.
        leave_watch_session(watch)
    if not fill_only:
        # Not for an import: it promised the date already on a viewing stands.
        carry_completion_up(user, subject)
    return watch


def speaks_on_its_own(watch: TvWatch) -> bool:
    """Whether a viewing ticked in a run says something the run's note does not.

    A grade, a review, or an audience of its own: any of them takes it out of the
    run, so it carries a note of its own rather than riding in one addressed to
    somebody else.
    """
    if watch.rating is not None or watch.review:
        return True
    return watch.session_id is not None and watch.visibility != watch.session.visibility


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
        retract(watch, forget=forget)
    _clear_bare_ticks_under(user, subject)
    if not isinstance(subject, TvEpisode):
        # Their own word goes first, because they are the one taking it back;
        # then what survived the sweep is counted again. A season whose episode
        # three they graded on its own keeps that viewing, so it lands on
        # "watching" with one seen rather than on nothing at all.
        clear_progress(user, subject)
    recompute_progress(user, subject)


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
        held = _subject_watch(user, season)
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

    ``bulk_create`` is the whole point: it sends no ``post_save``, so a hundred
    episodes ticked at once raise no hundred activities. An episode already logged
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


def _untick_episodes(user, episodes):
    """Drop the plain ticks for these episodes, keeping any graded or reviewed."""
    episodes = list(episodes)
    if not episodes:
        return
    TvWatch.objects.filter(user=user, episode__in=episodes, rating__isnull=True, review="").delete()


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
    _bare_ticks_under(user, subject).delete()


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
    _bare_ticks_under(user, subject).filter(source=source, source_ref="").delete()


def _subject_watch(user, subject):
    """Return the viewing that speaks for a subject: a graded or reviewed one first."""
    entries = TvWatch.objects.filter(user=user, **{subject_field(subject): subject})
    return entries.exclude(rating__isnull=True, review="").first() or entries.first()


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
):
    """Create or update the one viewing that federates on a subject's behalf.

    ``visibility`` is what the member chose, if they chose; a new viewing that
    names none takes their default, and an existing one keeps its own.
    ``sweeping`` are the episodes ticked in its picker, which its note names;
    ``finished_before`` is whether the subject was already watched, which makes
    a grade or words given now a rating or a review of it.
    """
    field = subject_field(subject)
    entry = _subject_watch(user, subject)
    if entry is None:
        entry = TvWatch(user=user, visibility=default_for(user), **{field: subject})
    entry.sweeping = sweeping
    entry.finished_before = finished_before
    if fill_only and entry.pk:
        # Only the gaps. A viewing the member already has keeps its date, and
        # keeps whatever they graded or wrote about it. A review that fills one
        # brings its spoiler warning with it: the warning is about those words.
        entry.rating = entry.rating if entry.rating is not None else rating
        if not entry.review and review:
            entry.review = review
            entry.spoiler = bool(spoiler)
        entry.filling_in = True
        entry.save()
        return entry
    entry.filling_in = fill_only
    was = (entry.watched_date, entry.watched_precision) if entry.pk else None
    entry.watched_date = watched_date
    entry.watched_precision = watched_precision
    entry.rating = rating
    entry.review = review or ""
    entry.spoiler = bool(spoiler and entry.review)
    if visibility:
        entry.visibility = visibility
    entry.save()
    carry_the_sweep(user, entry, was)
    return entry
