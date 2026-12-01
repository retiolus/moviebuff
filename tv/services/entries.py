"""What a member does with a series, a season or an episode: every gesture in one place.

One function per gesture, whoever makes it, so a rule written here holds on every path.
"""

from __future__ import annotations

from django.db import transaction
from django.utils import timezone

from moviebuff.time_zones import active_zone_name
from moviebuff.viewing_dates import Precision, date_of, day_in, is_news, redated
from moviebuff.viewings import (
    BARE,
    NotOutYet,
    beside_the_grade_holder,
    given_grade,
    grade_holder,
    grade_of,
    graded_at,
    one_gesture_at_a_time,
    refuse_before_the_first,
    regrade,
    review_written,
    same_day_as,
    undated_among,
)
from moviebuff.visibility import default_for

from ..models import TvEpisode, TvWatch, subject_field
from ..selectors import logged_watch
from .completion import carry_completion_up
from .notes import said
from .progress import recompute_progress, set_progress, take_back_giving_up
from .publishing import watch_written, watches_rewritten
from .removals import remove_viewing, untickable
from .runs import settle_watch_session
from .sweeps import carry_the_sweep, restamp_the_sweep
from .viewings import (
    may_be_logged,
    quick_watch,
    set_watched,
    step_out_of_its_evening,
    tick_in_a_run,
)
from .watchlist import clear_watchlist_after


def tick(user, subject):
    """Log ``subject`` as seen now, a rewatch if it was seen; ``None`` if logged today."""
    if not may_be_logged(subject):
        raise NotOutYet
    if logged_watch(subject, user) is None:
        return quick_watch(user, subject)
    again = TvWatch(
        user=user,
        watched_date=timezone.now(),
        watched_precision=Precision.DAY,
        visibility=default_for(user),
        **{subject_field(subject): subject},
    )
    return log_viewing(user, again, was=None, rewatch=True)


def mark_watched(user, subject, *, announce=False, forget=False, **viewing):
    """Mark ``subject`` watched from its picker; ``None`` when nothing changed.

    ``forget`` takes the old posts of the cleared episodes down with them.
    """
    held = logged_watch(subject, user)
    if held is None and not may_be_logged(subject):
        raise NotOutYet
    if held is not None and _picked_as_it_stands(user, held, viewing):
        return None
    sent = is_news(
        viewing["watched_date"],
        viewing["watched_precision"],
        announce=announce,
        review=viewing.get("review", ""),
    )
    if held is None and _tonight(subject, viewing):
        return _into_the_evening(user, subject, viewing)
    return set_watched(user, subject, sent=sent, forget=forget, **viewing)


def _tonight(subject, viewing) -> bool:
    """Whether a form logs one episode today."""
    moment = viewing["watched_date"]
    return (
        isinstance(subject, TvEpisode)
        and viewing["watched_precision"] == Precision.DAY
        and moment is not None
        and day_in(moment, viewing.get("watched_zone") or active_zone_name())
        == timezone.localdate()
    )


def _into_the_evening(user, episode, viewing):
    """Log an episode seen today into its evening, as a tick does; a grade gets its own post."""
    with transaction.atomic():
        entry = tick_in_a_run(
            user, episode, viewing["watched_date"], visibility=viewing.get("visibility") or None
        )
        settle_watch_session(entry.session, viewing["watched_date"], sent=True)
    clear_watchlist_after(entry)
    review = viewing.get("review") or ""
    if viewing.get("rating") is None and not review:
        return entry
    entry.rating = viewing.get("rating")
    entry.review = review
    entry.spoiler = bool(viewing.get("spoiler") and review)
    entry.language = viewing.get("language", "") if review else ""
    return log_viewing(user, entry, was=date_of(entry))


def _picked_as_it_stands(user, held, viewing) -> bool:
    """Whether a picker sent for ``held`` would change nothing."""
    review = viewing.get("review") or ""
    asked = (
        viewing.get("rating"),
        review,
        viewing["watched_date"] if viewing["watched_precision"] != Precision.UNKNOWN else None,
        bool(viewing.get("spoiler") and review),
        viewing.get("visibility") or held.visibility,
        viewing["watched_precision"],
        viewing.get("watched_zone") or held.watched_zone,
        viewing.get("language", "") if review else "",
    )
    if asked != said(held):
        return False
    picked = set(viewing.get("episodes_watched", ()))
    ticked = TvWatch.objects.filter(user=user, episode__in=picked).values("episode").distinct()
    if ticked.count() != len(picked):
        return False
    return not untickable(user, viewing.get("episodes_unwatched", ())).exists()


def catch_up(user, episodes, *, watched_date, visibility=None, announce=False):
    """Tick off what aired since a show or a season was marked watched, as one evening.

    Episodes join a run like a season-page tick; runs are settled once their last episode is in.
    """
    current = None
    ticked = []
    sent = is_news(watched_date, Precision.DAY, announce=announce)
    with transaction.atomic():
        for episode in sorted(episodes, key=lambda e: (e.season.season_number, e.episode_number)):
            if TvWatch.objects.filter(user=user, episode=episode).exists():
                continue
            entry = tick_in_a_run(
                user, episode, watched_date, visibility=visibility, joining=current
            )
            ticked.append(entry)
            if current is not None and entry.session_id != current.pk:
                # Opening the new run closed this one in the database: settling the held copy would
                # reopen it.
                current.refresh_from_db(fields=["closed_at"])
                settle_watch_session(current, watched_date, sent=sent)
            current = entry.session
        if current is not None:
            settle_watch_session(current, watched_date, sent=sent)
    first_of_season = {entry.episode.season_id: entry for entry in reversed(ticked)}
    for entry in reversed(first_of_season.values()):
        clear_watchlist_after(entry)


def log_viewing(user, entry, *, was, announce=False, imported=False, rewatch=False):
    """Write a new viewing of a subject, or correct one; ``None`` when nothing changed.

    The grade stays on the first viewing; ``imported`` sends nothing and may write an earlier one.
    A new viewing dates an undated one, unless it is a ``rewatch``.
    """
    with transaction.atomic():
        one_gesture_at_a_time(user)
        viewings = TvWatch.objects.filter(
            user=user, **{subject_field(entry.subject): entry.subject}
        )
        return _write_viewing(
            user, entry, viewings, was=was, announce=announce, imported=imported, rewatch=rewatch
        )


def _write_viewing(user, entry, viewings, *, was, announce, imported=False, rewatch=False):
    """The body of :func:`log_viewing`, the member's account held."""
    subject = entry.subject
    dated_now = False
    if entry.pk is None:
        if same_day_as(viewings, entry.watched_date, entry.watched_precision) is not None:
            return None
        if not may_be_logged(subject):
            raise NotOutYet
        if (
            not imported
            and not viewings.exists()
            and _tonight(
                subject,
                {
                    "watched_date": entry.watched_date,
                    "watched_precision": entry.watched_precision,
                    "watched_zone": entry.watched_zone,
                },
            )
        ):
            return _into_the_evening(
                user,
                subject,
                {
                    "watched_date": entry.watched_date,
                    "visibility": entry.visibility,
                    "rating": entry.rating,
                    "review": entry.review,
                    "spoiler": entry.spoiler,
                    "language": entry.language,
                },
            )
        undated = None if rewatch else undated_among(viewings)
        if undated is not None:
            undated.watched_date = entry.watched_date
            undated.watched_precision = entry.watched_precision
            undated.watched_zone = entry.watched_zone
            entry, was = undated, (None, Precision.UNKNOWN, "")
            dated_now = is_news(entry.watched_date, entry.watched_precision)
    # Read from the database: the form has already written onto ``entry``.
    stored = TvWatch.all_viewings.get(pk=entry.pk) if entry.pk is not None else None
    before = said(stored) if stored is not None else None
    others = viewings.exclude(pk=entry.pk) if entry.pk is not None else viewings
    if not imported:
        refuse_before_the_first(
            entry,
            stored.watched_date if stored else None,
            entry.watched_date,
            entry.watched_precision,
            entry.watched_zone,
            others,
        )
    holder, holds_the_grade = beside_the_grade_holder(entry, entry.watched_date, others)
    given = given_grade(grade_holder(viewings))
    grade = grade_of(entry)
    if (stored is None or dated_now) and grade == BARE:
        grade = given[0]
    at = graded_at(grade, given, imported=imported)
    entry.rating, entry.review, entry.spoiler, entry.language = grade if holds_the_grade else BARE
    entry.graded_at = at if holds_the_grade else None
    held_grade = BARE if holds_the_grade else grade
    if (
        before is not None
        and said(entry) == before
        and (holder is None or grade_of(holder) == held_grade)
    ):
        return None
    sent = is_news(
        entry.watched_date, entry.watched_precision, announce=announce, review=entry.review
    )
    # One write: a season moved without its episodes is the correction undone by the next tick.
    with transaction.atomic():
        # Settled before the viewing is written: the note it raises reads the standing.
        take_back_giving_up(user, subject, dated=entry.watched_date)
        entry.save()
        left = step_out_of_its_evening(entry, before)
        if left is not None:
            sent = left
        watch_written(
            entry,
            was=before,
            sent=sent and not imported,
            news=not imported and (dated_now or review_written(entry.review, before)),
            quiet=imported,
        )
        watches_rewritten(carry_the_sweep(user, entry, was), quiet=imported)
        if holder is not None:
            held = said(holder)
            if regrade(holder, held_grade, None if holds_the_grade else at):
                watch_written(
                    holder,
                    was=held,
                    sent=is_news(holder.watched_date, holder.watched_precision),
                    news=not imported and review_written(holder.review, held),
                    quiet=imported,
                )
    restamp_the_sweep(user, entry)
    recompute_progress(user, subject)
    if isinstance(subject, TvEpisode):
        # A date corrected on an episode moves the season it finished; one on the season is the
        # member's own.
        watches_rewritten(carry_completion_up(user, subject), quiet=imported)
    stood = date_of(stored) if stored is not None else None
    if not imported and redated(stood, date_of(entry)):
        clear_watchlist_after(entry)
    return entry


def delete_viewing(watch, *, forget=False):
    """Take one viewing out of the member's history, and count again where they stand."""
    remove_viewing(watch, forget=forget)
    # One fewer episode seen is a fact about the season and the series too.
    recompute_progress(watch.user, watch.subject)


def set_standing(user, subject, state):
    """Say where the member stands on a show or a season; see :func:`.progress.set_progress`.

    "Watching" and "Dropped" need a run under way, which something not started cannot be in.
    """
    if not may_be_logged(subject):
        raise NotOutYet
    return set_progress(user, subject, state)
