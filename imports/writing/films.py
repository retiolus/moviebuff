"""Writing a film an import names onto the member's account.

Under the rule :mod:`imports.services` states: complete, never replace.
"""

from __future__ import annotations

from django.utils import timezone
from django.utils.translation import gettext_lazy as _
from django.utils.translation import ngettext

from imports.sources import WATCHED, WATCHLIST
from imports.writing.shared import day_of, joined, viewing_date
from moviebuff.viewing_dates import Precision
from moviebuff.visibility import default_for
from movies.models import Watched, Watchlist
from movies.publishing import publish_viewing, publish_watchlist_line
from movies.selectors import logged_entry

# How long a review may be. A source is free to hand over more than the column holds.
MOVIE_REVIEW_LIMIT = 500


def write_movie(user, item, movie, source_key):
    """Write one film row, returning what it did or ``""`` if it had nothing to add."""
    if item.shelf == WATCHLIST:
        # Indexed rather than unpacked: ``_`` is gettext in this module, and
        # binding it here would make it a local for the whole function.
        created = not Watchlist.objects.live().filter(user=user, movie=movie).exists()
        if created:
            line = Watchlist.objects.create(user=user, movie=movie, visibility=default_for(user))
            publish_watchlist_line(line, sent=False)
        return _("Added to your watchlist.") if created else ""
    if item.shelf != WATCHED:
        # A film has no "watching" and no "dropped" here. Leaving it alone is
        # better than quietly inventing a shelf for it.
        return ""
    if item.viewings:
        return _write_viewings(user, item, movie, source_key)
    entry = logged_entry(movie, user)
    if entry is None:
        review = (item.review or "")[:MOVIE_REVIEW_LIMIT]
        entry = Watched.objects.create(
            user=user,
            movie=movie,
            **viewing_date(item.watched_date),
            rating=item.rating,
            review=review,
            spoiler=bool(item.spoiler and review),
            source=source_key,
            source_ref=item.source_ref,
            visibility=default_for(user),
        )
        publish_viewing(entry, sent=False)
        return _("Logged as watched.")
    return _fill_in(entry, item, source_key, limit=MOVIE_REVIEW_LIMIT)


def _write_viewings(user, item, movie, source_key):
    """Write each viewing the source logged that this account does not hold yet.

    The grade and the review are the film's, not one viewing's, so they go where
    a log made here would have put them: on the viewing the film's page shows.
    """
    already_logged = logged_entry(movie, user) is not None
    refs = [ref for ref, _on in item.viewings]
    # Looked for on every film and among taken-back viewings: a reference is the
    # member's own for that source, so the same export read twice writes nothing,
    # a viewing they removed stays removed, and one filed under another film by an
    # earlier, wrong match is not written a second time.
    spent = set(
        Watched.all_viewings.filter(user=user, source=source_key, source_ref__in=refs).values_list(
            "source_ref", flat=True
        )
    )
    elsewhere = Watched.objects.filter(user=user, movie=movie).exclude(
        source=source_key, source_ref__in=refs
    )
    plays = [(ref, day_of(on)) for ref, on in item.viewings if ref not in spent]
    written = 0
    for ref, day in _not_logged_yet(plays, list(elsewhere)):
        entry = Watched.objects.create(
            user=user,
            movie=movie,
            **viewing_date(day),
            source=source_key,
            source_ref=ref[:255],
            visibility=default_for(user),
        )
        publish_viewing(entry, sent=False)
        written += 1
    done = []
    if written:
        done.append(
            ngettext("Logged %(count)s viewing.", "Logged %(count)s viewings.", written)
            % {"count": written}
        )
    entry = logged_entry(movie, user)
    if entry is not None:
        filled = _fill_in(entry, item, source_key, limit=MOVIE_REVIEW_LIMIT)
        # Said only of a film the member had logged before: on one this import
        # brought in, the grade is part of what "logged" already says.
        if already_logged:
            done.append(filled)
    return joined(*done)


def _not_logged_yet(plays, logged):
    """Return the viewings no viewing already on the account stands for.

    A viewing logged here some other way — by hand, from another service — is the
    same evening as one arriving, and stands for it, but for one at most: two
    plays of a film on one evening are two viewings. The closest match is taken
    first: the same day, then a viewing dated only to its month or year, then one
    with no date. A viewing arriving without a day is matched by whatever is left.
    """
    free = list(logged)
    pending = list(plays)
    for stands_for in (_same_day, _same_month_or_year, _either_undated):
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


def _either_undated(viewing, day) -> bool:
    return day is None or viewing.watched_date is None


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
    publish_viewing(entry, sent=False)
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
