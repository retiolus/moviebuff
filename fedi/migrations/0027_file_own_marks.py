"""Say of every note already posted from here which shelf it puts its subject on.

The column arrived in the migration before this one, empty, and a page showing
the marks behind a shelf reads it and nothing else — so until this runs, that
page is blank for everything posted before today.

Kept apart from the column for the same reason its remote counterpart is: adding
a column and filling it are two things that can be applied at different times,
and this one is safe to run again.
"""

from django.db import migrations

BATCH = 500


def file_what_is_posted(apps, schema_editor):
    # The rule the column is filled by from now on, so what is filed here and
    # what is posted next are worked out by one rule rather than by two.
    from fedi.cards import note_action

    Activity = apps.get_model("fedi", "FediActivity")
    filed = []
    for row in Activity.objects.filter(type__in=["Create", "Update"]).iterator():
        payload = row.payload if isinstance(row.payload, dict) else {}
        obj = payload.get("object")
        if not isinstance(obj, dict):
            continue
        row.action = note_action(obj)
        filed.append(row)
        if len(filed) >= BATCH:
            Activity.objects.bulk_update(filed, ["action"])
            filed.clear()
    if filed:
        Activity.objects.bulk_update(filed, ["action"])


class Migration(migrations.Migration):

    dependencies = [
        ("fedi", "0026_activity_action"),
    ]

    operations = [
        # Nothing to undo: the column goes with the migration that adds it.
        migrations.RunPython(file_what_is_posted, migrations.RunPython.noop),
    ]
