"""Give back the reviews an import cut short before it kept them whole (:mod:`imports.writing`).

Only a review still as the import left it is rewritten, through the door a correction takes,
and nothing is delivered; a post the member deleted stays deleted.
"""

from __future__ import annotations

from django.db.models import Q

from connectors.letterboxd_export import plain_text
from imports.models import ImportItem
from moviebuff.viewing_dates import date_of
from moviebuff.viewings import SOURCE_LETTERBOXD, kept_review
from movies.entries import log_viewing as log_film
from movies.models import Watched
from tv.models import TvWatch
from tv.services.entries import log_viewing as log_series

# Where an earlier import cut a review, and left it HTML from Letterboxd.
FILM_CUT = 500
SERIES_CUT = 2000


def restore_cut_reviews(*, dry_run: bool = False) -> int:
    """Rewrite every review an import cut or left in HTML; return how many there are."""
    restored = set()
    written = ImportItem.objects.filter(state=ImportItem.APPLIED).exclude(review="")
    for item in written.select_related("job", "season").iterator(chunk_size=500):
        whole = kept_review(_read(item))
        for row in _left_cut(item):
            if row.review == whole or (type(row), row.pk) in restored:
                continue
            restored.add((type(row), row.pk))
            if not dry_run:
                _rewrite(row, whole)
    if not dry_run:
        _read_letterboxd_as_plain_text()
    return len(restored)


def _read(item) -> str:
    return plain_text(item.review) if item.job.source == SOURCE_LETTERBOXD else item.review


def _left_cut(item):
    """The member's viewings still holding the review exactly as the import cut it."""
    user_id = item.job.user_id
    standing = Q(activity__isnull=True) | Q(activity__deleted_at__isnull=True)
    if item.movie_id:
        return Watched.objects.filter(
            standing, user_id=user_id, movie_id=item.movie_id, review=item.review[:FILM_CUT]
        )
    show_id = item.show_id or (item.season.show_id if item.season_id else None)
    if show_id is None:
        return TvWatch.objects.none()
    return TvWatch.objects.filter(
        Q(show_id=show_id) | Q(season__show_id=show_id) | Q(episode__season__show_id=show_id),
        standing,
        user_id=user_id,
        review=item.review[:SERIES_CUT],
    )


def _rewrite(row, whole: str) -> None:
    if isinstance(row, Watched):
        log_film(
            row.user,
            row,
            watched_date=row.watched_date,
            watched_precision=row.watched_precision,
            watched_zone=row.watched_zone,
            rating=row.rating,
            review=whole,
            spoiler=row.spoiler,
            visibility=row.visibility,
            imported=True,
        )
        return
    was = date_of(row)
    row.review = whole
    log_series(row.user, row, was=was, imported=True)


def _read_letterboxd_as_plain_text() -> None:
    """Rows read before Letterboxd's HTML was: what an import still to finish writes, plain."""
    rows = ImportItem.objects.filter(job__source=SOURCE_LETTERBOXD).exclude(review="")
    changed = []
    for item in rows.only("pk", "review").iterator(chunk_size=500):
        plain = plain_text(item.review)
        if plain != item.review:
            item.review = plain
            changed.append(item)
    ImportItem.objects.bulk_update(changed, ["review"], batch_size=500)
