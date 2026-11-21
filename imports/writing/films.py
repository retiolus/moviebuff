"""Writing a film an import names onto the member's account.

Under the rule :mod:`imports.services` states: complete, never replace.
"""

from __future__ import annotations

import datetime

from django.utils import timezone
from django.utils.translation import gettext_lazy as _
from django.utils.translation import ngettext

from imports.sources import WATCHED, WATCHLIST
from imports.writing.shared import Unwritten, day_of, joined, viewing_date
from moviebuff.viewing_dates import Precision
from moviebuff.viewings import BARE, Held, taken_back_that_day
from moviebuff.visibility import default_for
from moviebuff.watchlists import shelve
from movies.entries import log_viewing
from movies.models import Watched, WatchedRemoval, Watchlist
from movies.publishing import publish_viewing, publish_watchlist_line
from movies.selectors import has_come_out, logged_entry

# How long a review may be. A source is free to hand over more than the column holds.
MOVIE_REVIEW_LIMIT = 500


def held_movie(user, item, movie) -> str:
    """Why the entry rules hold this film row back until the member ticks it, or ``""``."""
    graded = item.rating is not None or bool(item.review)
    if item.shelf == WATCHLIST or (item.shelf != WATCHED and not graded):
        return ""
    if not has_come_out(movie):
        return Held.NOT_OUT
    if item.shelf != WATCHED:
        return "" if logged_entry(movie, user) is not None else Held.GRADE_ONLY
    days = [day for _ref, day in _plays(item)]
    if any(day is not None and day > timezone.localdate() for day in days):
        return Held.TO_COME
    removals = WatchedRemoval.objects.filter(user=user, movie=movie)
    if removals.exists():
        viewings = Watched.objects.filter(user=user, movie=movie)
        for day in days:
            dated = viewing_date(day)
            if taken_back_that_day(
                removals, viewings, dated["watched_date"], dated["watched_precision"]
            ):
                return Held.TAKEN_BACK
    return ""


def write_movie(user, item, movie, source_key):
    """Write one film row, returning what it did or ``""`` if it had nothing to add."""
    if item.shelf == WATCHLIST:
        entry, written = shelve(Watchlist, user, source=source_key, movie=movie)
        if written:
            publish_watchlist_line(entry, sent=False)
        return _("Added to your watchlist.") if written else ""
    held = held_movie(user, item, movie)
    if held in (Held.NOT_OUT, Held.TO_COME) or (held and held != item.held):
        return Unwritten(Held(held).label)
    entry = logged_entry(movie, user)
    if item.shelf != WATCHED:
        # A film has no "watching" and no "dropped" here: only a grade is written.
        if held == Held.GRADE_ONLY:
            return _write_plays(user, item, movie, source_key, [(item.source_ref, None)])
        return _fill_in(entry, item, source_key, limit=MOVIE_REVIEW_LIMIT) if entry else ""
    if not item.viewings and entry is not None and entry.watched_date is not None:
        # Not a diary: the film was seen, and the viewings here already say when.
        return _fill_in(entry, item, source_key, limit=MOVIE_REVIEW_LIMIT)
    return _write_plays(user, item, movie, source_key, _plays(item), again=bool(held))


def _plays(item) -> list:
    """Each viewing the row names, as its reference and its day."""
    if item.viewings:
        return [(ref, day_of(on)) for ref, on in item.viewings]
    return [(item.source_ref, item.watched_date)]


def _write_plays(user, item, movie, source_key, plays, *, again=False):
    """Write each viewing the account does not hold yet, through the film door.

    The grade goes on the first viewing, never over one given; ``again`` puts back taken-off ones.
    """
    already_logged = logged_entry(movie, user) is not None
    refs = [ref[:255] for ref, _on in plays]
    named = Watched.all_viewings.filter(user=user, source=source_key, source_ref__in=refs)
    if again:
        # The reference passes to the viewing put back; the one taken off keeps its day.
        named.filter(removed_at__isnull=False).update(source_ref="")
    spent = set(named.values_list("source_ref", flat=True))
    elsewhere = Watched.objects.filter(user=user, movie=movie).exclude(
        source=source_key, source_ref__in=refs
    )
    fresh = _not_logged_yet(
        [(ref, day) for ref, day in plays if ref[:255] not in spent], list(elsewhere)
    )
    fresh.sort(key=lambda play: (play[1] is None, play[1] or datetime.date.min))
    grade = BARE if already_logged else _grade_of(item)
    written = 0
    for ref, day in fresh:
        rating, review, spoiler = grade
        entry = log_viewing(
            user,
            Watched(user=user, movie=movie, source=source_key, source_ref=ref[:255]),
            **viewing_date(day),
            rating=rating,
            review=review,
            spoiler=spoiler,
            visibility=default_for(user),
            imported=True,
        )
        if entry is not None:
            written += 1
            grade = BARE
    done = []
    if written > 1 or (written and item.viewings):
        done.append(
            ngettext("Logged %(count)s viewing.", "Logged %(count)s viewings.", written)
            % {"count": written}
        )
    elif written:
        done.append(_("Logged as watched."))
    entry = logged_entry(movie, user)
    if entry is not None and already_logged:
        done.append(_fill_in(entry, item, source_key, limit=MOVIE_REVIEW_LIMIT))
    return joined(*done)


def _grade_of(item) -> tuple:
    review = (item.review or "")[:MOVIE_REVIEW_LIMIT]
    return item.rating, review, bool(item.spoiler and review)


def _not_logged_yet(plays, logged):
    """Return the plays no dated viewing on the account stands for: same day, or month or year."""
    free = list(logged)
    pending = list(plays)
    for stands_for in (_same_day, _same_month_or_year):
        unmatched = []
        for play in pending:
            match = next((viewing for viewing in free if stands_for(viewing, play[1])), None)
            if match is None:
                unmatched.append(play)
            else:
                free.remove(match)
        pending = unmatched
    return pending


def _same_day(viewing, day) -> bool:
    return (
        day is not None
        and viewing.watched_date is not None
        and viewing.watched_precision == Precision.DAY
        and timezone.localdate(viewing.watched_date) == day
    )


def _same_month_or_year(viewing, day) -> bool:
    if day is None or viewing.watched_date is None:
        return False
    logged = timezone.localdate(viewing.watched_date)
    if viewing.watched_precision == Precision.MONTH:
        return (logged.year, logged.month) == (day.year, day.month)
    return viewing.watched_precision == Precision.YEAR and logged.year == day.year


def _fill_in(entry, item, source_key, *, limit):
    """Add to a viewing the member already has, without touching what is there."""
    filled = []
    if entry.rating is None and item.rating is not None:
        entry.rating = item.rating
        filled.append("rating")
    if not entry.review and item.review:
        entry.review = item.review[:limit]
        # The warning is about those words, so it comes with them, and only then.
        entry.spoiler = bool(item.spoiler)
        filled.append("review")
    if not filled:
        return ""
    saved = [*filled, "spoiler"] if "review" in filled else filled
    entry.save(update_fields=[*saved, *_claim(entry, item, source_key)])
    publish_viewing(entry, sent=False, quiet=True)
    if len(filled) == 2:
        return _("Added the rating and the review you had not recorded.")
    if "rating" in filled:
        return _("Added the rating you had not recorded.")
    return _("Added the review you had not recorded.")


def _claim(entry, item, source_key):
    """Name the import on a viewing logged here, but only if nothing else has.

    What it buys is the second run: the reference is what makes reading the same
    export again land on this row rather than beside it.
    """
    if entry.source_ref:
        return []
    entry.source = source_key
    entry.source_ref = item.source_ref
    return ["source", "source_ref"]
