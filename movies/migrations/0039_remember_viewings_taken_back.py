"""Remember every viewing of a film a member had already taken back.

From now on a removal leaves a trace whatever becomes of the row; the rows taken
back before then are still here, marked, and give the trace its first entries.
"""

from django.db import migrations


def remember_what_was_taken_back(apps, schema_editor):
    Watched = apps.get_model("movies", "Watched")
    WatchedRemoval = apps.get_model("movies", "WatchedRemoval")
    WatchedRemoval.objects.bulk_create(
        WatchedRemoval(
            user_id=row.user_id,
            movie_id=row.movie_id,
            watched_date=row.watched_date,
            watched_precision=row.watched_precision,
            source=row.source,
            removed_at=row.removed_at,
        )
        for row in Watched.objects.filter(removed_at__isnull=False).iterator()
    )


class Migration(migrations.Migration):
    dependencies = [("movies", "0038_watchlist_source_and_watched_removal")]

    operations = [migrations.RunPython(remember_what_was_taken_back, migrations.RunPython.noop)]
