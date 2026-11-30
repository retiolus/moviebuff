"""Remember every viewing of a series, a season or an episode a member had already taken back.

From now on a removal leaves a trace whatever becomes of the row; the rows taken
back before then are still here, marked, and give the trace its first entries.
"""

from django.db import migrations


def remember_what_was_taken_back(apps, schema_editor):
    TvWatch = apps.get_model("tv", "TvWatch")
    TvWatchRemoval = apps.get_model("tv", "TvWatchRemoval")
    TvWatchRemoval.objects.bulk_create(
        TvWatchRemoval(
            user_id=row.user_id,
            show_id=row.show_id,
            season_id=row.season_id,
            episode_id=row.episode_id,
            watched_date=row.watched_date,
            watched_precision=row.watched_precision,
            source=row.source,
            removed_at=row.removed_at,
        )
        for row in TvWatch.objects.filter(removed_at__isnull=False).iterator()
    )


class Migration(migrations.Migration):
    dependencies = [("tv", "0036_entry_source_and_watch_removal")]

    operations = [migrations.RunPython(remember_what_was_taken_back, migrations.RunPython.noop)]
