"""Collapse films that share a TMDB id, so the id can be made unique again.

``Movie.tmdb_id`` was unique in the initial schema and lost it in 0005 on the way
to becoming nullable. Restoring it needs the duplicates gone first, and they do
occur: both paths that catalogue a film — ``fedi.utils.ensure_movie`` and
``movies.views.handle_tmdb_redirect`` — look the id up and then create, so two
concurrent deliveries for the same film each find nothing and each insert.

Written whole rather than generated. A data step added to a migration that
``makemigrations`` has just written never runs on the dev mirror, which applies
the file the moment it appears. Re-runnable by design: a database already free
of duplicates is left untouched.
"""

from django.db import migrations, models


def _survivor_and_losers(Movie):
    """Yield each duplicated TMDB id as the row that is kept and the ones merged.

    The oldest row wins. It is the one peers are most likely to already address,
    and the one whose id is written into notes that have already been published.
    """
    duplicated = (
        Movie.objects.exclude(tmdb_id=None)
        .values("tmdb_id")
        .annotate(count=models.Count("id"))
        .filter(count__gt=1)
        .values_list("tmdb_id", flat=True)
    )
    for tmdb_id in duplicated:
        rows = list(Movie.objects.filter(tmdb_id=tmdb_id).order_by("pk"))
        yield rows[0], rows[1:]


def _move_marks(apps, survivor, loser_ids):
    """Repoint everything filed against a merged film onto the surviving one.

    ``MovieAlias`` moves with the rest: its ``url`` is unique across the table,
    not per film, so two rows can never be carrying the same address and there is
    nothing here that can collide.
    """
    for label, name in (
        ("movies", "Watched"),
        ("movies", "Watchlist"),
        ("movies", "CustomWatchlistItem"),
        ("movies", "MovieAlias"),
        ("fedi", "FediRemoteActivity"),
        ("fedi", "FediRemoteReview"),
    ):
        model = apps.get_model(label, name)
        model.objects.filter(movie_id__in=loser_ids).update(movie=survivor)


def _collapse_shelf_duplicates(apps, survivor):
    """Leave one watchlist row per member, and one per custom list, after a merge.

    Neither table constrains its pairing, so merging two films a member had on
    their list twice would otherwise show the film twice. A viewing is left
    alone: two rows there are two viewings, which is what a rewatch is.
    """
    Watchlist = apps.get_model("movies", "Watchlist")
    seen = set()
    for entry in Watchlist.objects.filter(movie=survivor).order_by("pk"):
        if entry.user_id in seen:
            entry.delete()
        else:
            seen.add(entry.user_id)

    CustomWatchlistItem = apps.get_model("movies", "CustomWatchlistItem")
    seen = set()
    for item in CustomWatchlistItem.objects.filter(movie=survivor).order_by("pk"):
        if item.watchlist_id in seen:
            item.delete()
        else:
            seen.add(item.watchlist_id)


def collapse(apps, schema_editor):
    Movie = apps.get_model("movies", "Movie")
    for survivor, losers in _survivor_and_losers(Movie):
        loser_ids = [row.pk for row in losers]
        _move_marks(apps, survivor, loser_ids)
        _collapse_shelf_duplicates(apps, survivor)
        Movie.objects.filter(pk__in=loser_ids).delete()


class Migration(migrations.Migration):
    dependencies = [
        ("movies", "0019_movie_genres"),
        # Both marks this repoints have to exist: 0021 created the remote review
        # with its film, 0024 gave the stored mark one.
        ("fedi", "0024_remote_mark_subject"),
    ]

    # Irreversible in substance, not in schema: the merged rows are gone. Left as
    # a no-op backwards so the migration before it stays reachable.
    operations = [migrations.RunPython(collapse, migrations.RunPython.noop)]
