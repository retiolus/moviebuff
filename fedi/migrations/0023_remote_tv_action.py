"""Work out again what each TV mark already received records.

``FediRemoteActivity.action`` is a cache of one rule, worked out on arrival —
and the rule used to read a TV mark's standing out of its sentence, where it
does not reliably appear. Everything ingested until now is filed by that
reading, so it is read again by the current one. That is why the rule is
imported rather than copied: rebuilding a cache means rebuilding it the way it
is computed today, not the way it was when this file was written.

Only marks carrying a standing are touched — a film's note was never read this
way and has nothing to correct.
"""

from django.db import migrations

BATCH = 500


def recompute(apps, schema_editor):
    from fedi.cards import note_action

    Activity = apps.get_model("fedi", "FediRemoteActivity")
    corrected = []
    rows = Activity.objects.filter(payload__object__has_key="watchState")
    for row in rows.iterator():
        payload = row.payload if isinstance(row.payload, dict) else {}
        obj = payload.get("object")
        if not isinstance(obj, dict):
            continue
        action = note_action(obj)
        if action == row.action:
            continue
        row.action = action
        corrected.append(row)
        if len(corrected) >= BATCH:
            Activity.objects.bulk_update(corrected, ["action"])
            corrected.clear()
    if corrected:
        Activity.objects.bulk_update(corrected, ["action"])


class Migration(migrations.Migration):

    dependencies = [
        ("fedi", "0022_activity_object_id"),
    ]

    operations = [
        # Nothing to undo: the rows hold what the rule says they hold, and the
        # reading this replaces was the one that could not tell.
        migrations.RunPython(recompute, migrations.RunPython.noop),
    ]
