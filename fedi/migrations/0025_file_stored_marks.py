"""File every mark already stored under the title it is about.

The columns arrived in the migration before this one, empty, and a shelf reads
them and nothing else — so until this runs, a peer's shelves are blank however
much they have marked. Kept apart from the columns because it is safe to run
again and they are not: this only ever recomputes what the payload already says,
so a shelf that came out empty is one run away from being right.

Only what this server already holds can be filed. A title nobody ever ingested
has no row to point at, and inventing one is not this migration's job — the next
mark about it brings it in, and the mark is filed as it is stored from then on.
"""

from django.db import migrations

BATCH = 500


def _title(obj, Movie, TvShow):
    """Return the rows a note names, looked up and never created.

    The same three ways :func:`fedi.shelves.title_named_by` reads a note, spelled
    out here against the models as they stood: a migration has to keep working
    when the code it was written beside has moved on.
    """
    identity = obj.get("tv")
    if isinstance(identity, dict) and identity.get("tmdb_id") is not None:
        return None, TvShow.objects.filter(tmdb_id=identity["tmdb_id"]).first()
    named = obj.get("movie")
    if isinstance(named, dict) and named.get("tmdb_id") is not None:
        return Movie.objects.filter(tmdb_id=named["tmdb_id"]).first(), None
    from fedi.utils_remote import local_movie_id, local_movie_id_in

    ours = local_movie_id_in(obj.get("content")) or local_movie_id(obj.get("url"))
    return (Movie.objects.filter(pk=ours).first() if ours else None), None


def file_what_is_stored(apps, schema_editor):
    # Pure readers over a payload, and the same two the columns are filled by
    # from now on: what is filed here and what arrives next are worked out by
    # one rule rather than by two that can drift apart.
    from fedi.cards import note_moment, note_rating

    Activity = apps.get_model("fedi", "FediRemoteActivity")
    Movie = apps.get_model("movies", "Movie")
    TvShow = apps.get_model("tv", "TvShow")

    filed = []
    columns = ["movie", "show", "marked_at", "rating"]
    for row in Activity.objects.filter(type__in=["Create", "Update"]).iterator():
        payload = row.payload if isinstance(row.payload, dict) else {}
        obj = payload.get("object")
        if not isinstance(obj, dict):
            continue
        row.movie, row.show = _title(obj, Movie, TvShow)
        row.marked_at = note_moment(obj)
        row.rating = note_rating(obj)
        filed.append(row)
        if len(filed) >= BATCH:
            Activity.objects.bulk_update(filed, columns)
            filed.clear()
    if filed:
        Activity.objects.bulk_update(filed, columns)


class Migration(migrations.Migration):

    dependencies = [
        ("fedi", "0024_remote_mark_subject"),
    ]

    operations = [
        # Nothing to undo: the columns go with the migration that adds them.
        migrations.RunPython(file_what_is_stored, migrations.RunPython.noop),
    ]
