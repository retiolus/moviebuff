"""What a member does with a series, a season or an episode: every gesture in one place.

Each gesture is one function, whoever makes it — the site's views today, a media
server or an import as they move over — so a rule written here holds on every
path. Each says what it did to the publisher (:mod:`tv.services.publishing`) as it
does it.
"""

from __future__ import annotations

from django.db import transaction

from moviebuff.viewing_dates import Precision, is_news
from moviebuff.viewings import BARE, SOURCE_MANUAL, NotOutYet, beside_the_grade_holder, regrade

from ..models import TvEpisode, TvWatch, subject_field
from .completion import carry_completion_up
from .notes import review_written, said
from .progress import recompute_progress, set_progress, take_back_giving_up
from .publishing import watch_written, watches_rewritten
from .removals import remove_viewing
from .runs import leave_watch_session, settle_watch_session
from .sweeps import carry_the_sweep, restamp_the_sweep
from .viewings import (
    has_aired,
    quick_watch,
    set_watched,
    speaks_on_its_own,
    subject_watch,
    tick_in_a_run,
)


def tick(user, subject, *, source=SOURCE_MANUAL):
    """Log ``subject`` as seen now — the one-tap tick; see :func:`.viewings.quick_watch`."""
    if not has_aired(subject):
        raise NotOutYet
    return quick_watch(user, subject, source=source)


def mark_watched(user, subject, *, announce=False, **viewing):
    """Mark ``subject`` watched from its picker; see :func:`.viewings.set_watched`.

    ``viewing`` is what :func:`.viewings.set_watched` takes. A subject the member has
    no viewing of yet must have come out.
    """
    held = subject_watch(user, subject)
    if held is None and not has_aired(subject):
        raise NotOutYet
    sent = is_news(
        viewing["watched_date"],
        viewing["watched_precision"],
        announce=announce,
        review=viewing.get("review", ""),
    )
    return set_watched(user, subject, sent=sent, **viewing)


def catch_up(user, episodes, *, watched_date, visibility=None, announce=False):
    """Tick off what aired since a show or a season was marked watched, as one evening.

    Each episode joins a run the way a tick on the season page does, so the
    evening raises one note naming them, not one each; the runs are settled once
    the last of their episodes is in, rather than rewritten tick by tick. Episodes
    of two seasons are two runs: the first is closed when the second opens, and is
    settled as it stands then, closed.
    """
    current = None
    sent = is_news(watched_date, Precision.DAY, announce=announce)
    with transaction.atomic():
        for episode in sorted(episodes, key=lambda e: (e.season.season_number, e.episode_number)):
            if TvWatch.objects.filter(user=user, episode=episode).exists():
                continue
            entry = tick_in_a_run(
                user, episode, watched_date, visibility=visibility, joining=current
            )
            if current is not None and entry.session_id != current.pk:
                # Opening the new run closed this one in the database, behind the
                # copy held here; settling the copy as it was would reopen it.
                current.refresh_from_db(fields=["closed_at"])
                settle_watch_session(current, watched_date, sent=sent)
            current = entry.session
        if current is not None:
            settle_watch_session(current, watched_date, sent=sent)


def log_viewing(user, entry, *, was, announce=False):
    """Write a new viewing of a subject from its log form, or correct one already there.

    ``entry`` comes with the form's answers already on it; ``was`` is the day it
    held before, ``None`` for a new one. The subject's one rating and one review
    belong to its first viewing still standing, so a grade given on a rewatch is
    written there and the rewatch keeps only its day.
    """
    subject = entry.subject
    if entry.pk is None and not has_aired(subject):
        raise NotOutYet
    # What its note said, read back as it is stored: the form has already written
    # its answers onto ``entry``.
    before = said(TvWatch.all_viewings.get(pk=entry.pk)) if entry.pk is not None else None
    others = TvWatch.objects.filter(user=user, **{subject_field(subject): subject})
    if entry.pk is not None:
        others = others.exclude(pk=entry.pk)
    holder, holds_the_grade = beside_the_grade_holder(entry, entry.watched_date, others)
    grade = (entry.rating, entry.review, entry.spoiler)
    if not holds_the_grade:
        entry.rating, entry.review, entry.spoiler = BARE
    sent = is_news(
        entry.watched_date, entry.watched_precision, announce=announce, review=entry.review
    )
    # One write: a season moved without the episodes it carries is the correction
    # undone by the next tick, and a grade moved is a grade nobody holds until both
    # rows are written.
    with transaction.atomic():
        # Settled before the viewing is written: the note it raises reads the standing.
        take_back_giving_up(user, subject, dated=entry.watched_date)
        entry.save()
        watch_written(
            entry, was=before, sent=sent, review_news=review_written(entry.review, before)
        )
        watches_rewritten(carry_the_sweep(user, entry, was))
        if holder is not None:
            held = said(holder)
            if regrade(holder, BARE if holds_the_grade else grade):
                watch_written(
                    holder,
                    was=held,
                    sent=is_news(holder.watched_date, holder.watched_precision),
                    review_news=review_written(holder.review, held),
                )
    if speaks_on_its_own(entry):
        # Saying something about one episode, or to somebody else, takes it out
        # of the run it was ticked in, so it can carry a note of its own.
        leave_watch_session(entry)
    restamp_the_sweep(user, entry)
    recompute_progress(user, subject)
    if isinstance(subject, TvEpisode):
        # A date corrected on an episode moves the season it finished. A date
        # corrected on the season itself is the member telling us when they
        # finished it, and is left where they put it.
        watches_rewritten(carry_completion_up(user, subject))
    return entry


def delete_viewing(watch, *, forget=False):
    """Take one viewing out of the member's history, and count again where they stand."""
    remove_viewing(watch, forget=forget)
    # One fewer episode seen is a fact about the season and the series too.
    recompute_progress(watch.user, watch.subject)


def set_standing(user, subject, state, *, source=SOURCE_MANUAL):
    """Say where the member stands on a show or a season; see :func:`.progress.set_progress`.

    "Watching" and "Dropped" both describe a run under way, which nothing that has
    not started yet can be in.
    """
    if not has_aired(subject):
        raise NotOutYet
    return set_progress(user, subject, state, source=source)
