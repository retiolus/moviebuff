"""Writing a film an import names onto the member's account.

Under the rule :mod:`imports.services` states: complete, never replace.
"""

from __future__ import annotations

from django.utils.translation import gettext_lazy as _

from imports.sources import WATCHED, WATCHLIST
from imports.writing.shared import viewing_date
from moviebuff.visibility import default_for
from movies.models import Watched, Watchlist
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
            Watchlist.objects.create(user=user, movie=movie, visibility=default_for(user))
        return _("Added to your watchlist.") if created else ""
    if item.shelf != WATCHED:
        # A film has no "watching" and no "dropped" here. Leaving it alone is
        # better than quietly inventing a shelf for it.
        return ""
    entry = logged_entry(movie, user)
    if entry is None:
        Watched.objects.create(
            user=user,
            movie=movie,
            **viewing_date(item.watched_date),
            rating=item.rating,
            review=(item.review or "")[:MOVIE_REVIEW_LIMIT],
            source=source_key,
            source_ref=item.source_ref,
            visibility=default_for(user),
        )
        return _("Logged as watched.")
    return _fill_in(entry, item, source_key, limit=MOVIE_REVIEW_LIMIT)


def _fill_in(entry, item, source_key, *, limit):
    """Add to a viewing the member already has, without touching what is there."""
    filled = []
    if entry.rating is None and item.rating is not None:
        entry.rating = item.rating
        filled.append("rating")
    if not entry.review and item.review:
        entry.review = item.review[:limit]
        filled.append("review")
    if not filled:
        return ""
    entry.save(update_fields=[*filled, *_claim(entry, item, source_key)])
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
