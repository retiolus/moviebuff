"""Folding two catalogue rows that turn out to name one film into the older."""

from django.db import transaction
from django.dispatch import Signal

from fedi.models import FediActivity, FediRemoteActivity, FediRemoteListItem, FediRemoteReview
from fedi.services.notes import withdraw_note_at
from fedi.utils_remote import local_movie_url
from moviebuff.viewing_dates import OLDEST_FIRST
from moviebuff.viewings import BARE, grade_of, regrade

from .models import MovieAlias, MovieExternalId, Watched, WatchedRemoval, Watchlist
from .publishing import publish_viewing, watchlist_line_rewritten

# Everything that names a film; what could collide is unique table-wide, so a plain update moves it.
ENTRIES_NAMING_A_MOVIE = (
    Watched,
    WatchedRemoval,
    Watchlist,
    MovieAlias,
    MovieExternalId,
    FediActivity,
    FediRemoteActivity,
    FediRemoteReview,
    FediRemoteListItem,
)


# Sent before ``drop`` is deleted, for the apps that file things against a film.
movie_merging = Signal()


def merge_movies(*, keep, drop):
    """Fold ``drop`` into ``keep``, delete it, and return ``keep``; ``keep`` should be the older."""
    if keep.pk == drop.pk:
        return keep
    with transaction.atomic():
        _collapse_shelf_duplicates(keep, drop)
        viewers = set(Watched.all_viewings.filter(movie=drop).values_list("user_id", flat=True))
        lines = list(Watchlist.objects.filter(movie=drop).exclude(ap_object_id=""))
        for model in ENTRIES_NAMING_A_MOVIE:
            model._base_manager.filter(movie=drop).update(movie=keep)
        _keep_the_old_address(keep, drop)
        movie_merging.send(sender=type(keep), keep=keep, drop=drop)
        drop.delete()
        _adopt_identity(keep, drop)
        _one_grade_each(keep, viewers)
        posted = Watched.all_viewings.filter(
            movie=keep, user_id__in=viewers, activity__deleted_at__isnull=True
        ).exclude(activity=None)
        for viewing in posted:
            publish_viewing(viewing, sent=False, quiet=True)
        for line in lines:
            line.movie = keep
            watchlist_line_rewritten(line)
    return keep


def _collapse_shelf_duplicates(keep, drop):
    """Leave a member who had both films on their watchlist with the live row on ``keep``."""
    on_keep = Watchlist.objects.live().filter(movie=keep).values("user_id")
    for row in Watchlist.objects.live().filter(movie=drop, user_id__in=on_keep):
        row.delete()
        withdraw_note_at(row.user, row.ap_object_id)


def _one_grade_each(keep, user_ids):
    """Leave each member one grade of the film, the latest they gave, on their first viewing."""
    for user_id in user_ids:
        viewings = list(Watched.objects.filter(user_id=user_id, movie=keep).order_by(*OLDEST_FIRST))
        graded = [v for v in viewings if v.rating is not None or v.review]
        if not graded:
            continue
        latest = graded[-1]
        grade = grade_of(latest)
        first, *later = viewings
        regrade(first, grade, latest.graded_at)
        for viewing in later:
            regrade(viewing, BARE)


def _keep_the_old_address(keep, drop):
    """File the merged film's own page as another address for the survivor.

    Not through ``remember_alias``, which refuses local addresses.
    """
    MovieAlias.objects.get_or_create(url=local_movie_url(drop.pk), defaults={"movie": keep})


def _adopt_identity(keep, drop):
    """Take on the ids the merged row carried and the survivor lacked.

    Run after the delete: both columns are unique.
    """
    adopted = [
        field
        for field in ("tmdb_id", "imdb_id")
        if not getattr(keep, field) and getattr(drop, field)
    ]
    if not adopted:
        return
    for field in adopted:
        setattr(keep, field, getattr(drop, field))
    keep.save(update_fields=adopted)
