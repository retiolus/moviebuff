"""Date every stored post by when it says it was written.

The column arrived empty in the migration before this one, and the pages that
show a peer's posts read it — so until this runs they fall back on arrival,
which is the order the column exists to stop them using. Kept apart from the
column because it is safe to run again and the column is not: this only ever
recomputes what the payload already says.

The ceiling is the row's own arrival rather than now. A post is dated by
whoever wrote it, but never later than the moment this server was holding it,
and for a row already stored that moment is ``created_at``.
"""

from django.db import migrations

BATCH = 500


def date_stored_posts(apps, schema_editor):
    # The same reader the column is filled by from now on, so what is written
    # here and what arrives next are worked out by one rule rather than by two
    # that can drift apart.
    from fedi.cards import note_published

    Activity = apps.get_model("fedi", "FediRemoteActivity")

    dated = []
    for row in Activity.objects.filter(published_at__isnull=True).iterator():
        payload = row.payload if isinstance(row.payload, dict) else {}
        obj = payload.get("object")
        if not isinstance(obj, dict):
            continue
        row.published_at = note_published(obj, row.created_at)
        dated.append(row)
        if len(dated) >= BATCH:
            Activity.objects.bulk_update(dated, ["published_at"])
            dated = []
    if dated:
        Activity.objects.bulk_update(dated, ["published_at"])


class Migration(migrations.Migration):
    dependencies = [
        ("fedi", "0033_fediremoteactivity_published_at_and_more"),
    ]

    operations = [
        migrations.RunPython(date_stored_posts, migrations.RunPython.noop),
    ]
