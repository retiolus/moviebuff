"""Publishing a viewing of a series, a season or an episode, as whoever wrote it says it went.

Every service that writes a viewing calls :func:`watch_written` with what the
viewing said before, and every one that takes a viewing back calls
:func:`watch_taken_back` with what became of the row. Nothing here guesses either
from the rows.
"""

from __future__ import annotations

from django.db import transaction

from fedi.models import FediActivity
from fedi.services.entry_notes import (
    announce_off_shelf,
    may_deliver,
    take_down,
    widest_standing,
)
from fedi.services.notes import forget_note, withdraw_note
from fedi.services.tv import RATING_POST, REVIEW_POST, episodes_in
from moviebuff.viewing_dates import OLDEST_FIRST, Precision, is_news

from ..models import TvWatch, subject_field
from ..selectors import published_as
from .notes import item_url, publish_tv_note, said
from .progress import recompute_progress, recount_around_what_was_typed
from .run_notes import unsay_watching_said_just_now
from .runs import resettle_after_a_tick_went, unsay_runs_about, withdraw_run_emptied_by
from .wording import (
    episodes_named,
    finish_told_before,
    said_afterwards,
    session_verb,
    spans_said,
    watch_wire_state,
)


def watch_written(
    watch: TvWatch,
    *,
    was: tuple | None,
    sent: bool,
    picked=None,
    finished_before=None,
    filling_in=False,
    review_news=False,
) -> None:
    """Publish what a viewing now says, after a write; ``was`` is :func:`said` before it.

    ``None`` for a viewing just written. ``sent`` is whether it is news, read only
    if it never published. ``picked`` are the episodes ticked in the picker it was
    saved from (``None`` without one), ``finished_before`` whether its subject was
    told finished before anything was ticked, and ``filling_in`` an import's write,
    which leaves a standing the member typed. ``review_news`` is the member having
    just written or rewritten its review, which is news whatever the note was.
    """
    spans = episodes_named(watch, picked)
    if was is not None and was == said(watch) and spans == spans_said(watch):
        return
    if published_as(watch) and watch.rating is None and not watch.review:
        # A rating or a review emptied of its grade and its words says nothing,
        # and rewritten it would announce the season finished a second time.
        withdraw_note(watch.user, watch.activity, watch.ap_object_id)
        forget_note(watch)
        return
    rewatch = is_a_rewatch(watch)
    if (
        not watch.episode_id
        and watch.activity is None
        and watch.rating is None
        and not watch.review
        and not rewatch
        and finish_told_before(watch, finished_before)
    ):
        # Nothing graded and nothing written about a season whose finish was
        # told already: there is nothing new to say, and saying it would post
        # that finish a second time.
        return
    # A bare tick inside a run says nothing on its own: the run's note speaks for
    # every episode in it, which is the whole reason a run exists. Grading or
    # reviewing one, or giving it an audience of its own, takes it out of the
    # run — see :func:`tv.services.viewings.speaks_on_its_own` — and it speaks again.
    if (
        watch.session_id
        and watch.rating is None
        and not watch.review
        and watch.visibility == watch.session.visibility
    ):
        return
    if watch.episode_id:
        # The note about to be raised says where the series stands, and the
        # standing is counted from the viewings underneath — this one included.
        # A write that is only filling in, as an import does, leaves a standing
        # the member typed.
        if filling_in:
            recount_around_what_was_typed(watch.user, watch.episode)
        else:
            recompute_progress(watch.user, watch.episode)
    moved = was is not None and was[4] != watch.visibility
    published = may_deliver(watch.user, "fedi_rating_review")
    post = ""
    if said_afterwards(watch, moved=moved, finished_before=finished_before) or (
        watch.session_id and (watch.rating is not None or watch.review)
    ):
        # A season graded after its finish was told, or an episode graded in the
        # evening that already said it was watched: a rating or a review of it.
        post = REVIEW_POST if watch.review else RATING_POST
    if watch.session_id and watch.activity is None:
        # Said beside its evening, and sent only if the evening was — and never for
        # a writer that sends nothing, as an import does.
        sent = sent and evening_sent(watch.session)
    if post:
        verb = "Reviewed" if post == REVIEW_POST else "Rated"
    elif spans:
        verb = session_verb(watch.level, spans, episodes_in(spans), False)
    else:
        verb = "Watched"
    if rewatch and verb.startswith("Watched"):
        verb = "Re" + verb[0].lower() + verb[1:]
    note = publish_tv_note(
        watch,
        wire_state=watch_wire_state(watch),
        verb=verb,
        watched_date=watch.watched_date,
        watched_precision=watch.watched_precision,
        delivered=published,
        sent=sent,
        watched=spans,
        post=post,
        review_news=review_news,
    )
    unsay_watching_said_just_now(watch, note, published=published)
    if watch.episode_id and moved:
        unsay_runs_about(watch)


def evening_sent(session) -> bool:
    """Whether a run's note went to the member's followers, or would if written now."""
    if session.activity is not None:
        return not session.activity.backfilled
    return is_news(session.last_tick_at, Precision.DAY)


def is_a_rewatch(watch: TvWatch) -> bool:
    """Whether another viewing of the same subject still standing comes before this one."""
    field = subject_field(watch.subject)
    first = (
        TvWatch.objects.filter(user=watch.user, **{field: watch.subject})
        .order_by(*OLDEST_FIRST)
        .first()
    )
    return first is not None and first.pk != watch.pk


def watch_taken_back(watch: TvWatch, *, destroyed: bool) -> None:
    """Say a viewing was taken back: its note withdrawn, or its subject off the shelf.

    A viewing taken back and kept is a shelf moving, not a sentence changing: its
    note stays published, and its readers are told the subject has left the shelf
    it named — once no other viewing of the subject is left there, and never about
    a note that does not stand. A viewing destroyed takes its note with it. Either
    way the run it was ticked in is rewritten without it, once the change has
    committed, since the run has to be counted without it.
    """
    if not destroyed:
        if watch.session_id:
            session_id, episode_id, arrived = watch.session_id, watch.episode_id, watch.created_at
            transaction.on_commit(
                lambda: resettle_after_a_tick_went(session_id, episode_id, arrived)
            )
        _left_the_shelf_if_it_was_the_last(watch)
        return
    take_down(watch.user, watch)
    if watch.removed_at is None:
        # One taken back before left the shelf then, and was said to then.
        _left_the_shelf_if_it_was_the_last(watch)
    if watch.session_id:
        # The run said "Finished Season 1" to everybody holding it. Taking one of
        # its episodes back has to reach that sentence, or the note and the shelf
        # it came from disagree for good.
        session_id, episode_id, arrived = watch.session_id, watch.episode_id, watch.created_at
        transaction.on_commit(lambda: resettle_after_a_tick_went(session_id, episode_id, arrived))
    elif watch.episode_id:
        transaction.on_commit(lambda: withdraw_run_emptied_by(watch))


def ticks_destroyed(watches) -> None:
    """Say a sweep of plain ticks was destroyed: :func:`watch_taken_back`, a run at a time.

    Each run they leave is settled once, after the commit, dated by the latest of
    them to have arrived, so whichever order they went in the run reads the same.
    """
    runs, spoke = {}, {}
    for watch in watches:
        if watch.activity_id:
            take_down(watch.user, watch)
            spoke.setdefault(watch.episode_id, watch)
        if watch.session_id:
            episode_id, arrived = runs.get(watch.session_id, (watch.episode_id, watch.created_at))
            runs[watch.session_id] = (episode_id, max(arrived, watch.created_at))
        elif watch.episode_id:
            transaction.on_commit(lambda watch=watch: withdraw_run_emptied_by(watch))
    for watch in spoke.values():
        _left_the_shelf_if_it_was_the_last(watch)
    for session_id, (episode_id, arrived) in runs.items():
        transaction.on_commit(
            lambda session_id=session_id, episode_id=episode_id, arrived=arrived: (
                resettle_after_a_tick_went(session_id, episode_id, arrived)
            )
        )


def watches_rewritten(rewritten) -> None:
    """Publish what each of these viewings says now; each comes with what it said before.

    For the viewings a write moved along with it — a season dated by its last
    episode, the episodes a corrected season carries — whose notes say the day too.
    """
    for watch, was in rewritten:
        watch_written(watch, was=was, sent=is_news(watch.watched_date, watch.watched_precision))


def _left_the_shelf_if_it_was_the_last(watch: TvWatch) -> None:
    """Tell, once, that a subject left the watched shelf when its last viewing there went.

    The readers of the notes still standing about it, those of the one that reached
    furthest; nothing when no viewing of it has a note left standing. An evening
    speaks for the episodes in it, and rewriting it is all they need.
    """
    field = subject_field(watch.subject)
    if TvWatch.objects.filter(user=watch.user, **{field: watch.subject}).exists():
        return
    told = TvWatch.all_viewings.filter(user=watch.user, **{field: watch.subject}).values("activity")
    announce_off_shelf(
        watch.user,
        widest_standing(FediActivity.objects.filter(pk__in=told)),
        item_url=item_url(watch),
        wire_state=watch_wire_state(watch),
    )
