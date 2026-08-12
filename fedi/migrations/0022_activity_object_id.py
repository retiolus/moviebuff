"""Publish, as columns, two things that were only ever inside the payload.

Which note an activity is about decides whether two rows are the same viewing
told twice — an edit federates as a second activity carrying the first one's
object — and until now every feed answered that by reading every payload it
could possibly show and comparing them in Python. What the note records decides
which tab of a profile it belongs under, and was worked out the same way.

Both are settled when the activity arrives from here on. This fills them in for
everything already stored.
"""

from django.db import migrations, models

BATCH = 500


def _fill(apps, schema_editor):
    # Pure functions, and the only readings of a payload that exist. Copying
    # them here would mean two answers to the same question the day one of them
    # is corrected.
    from fedi.cards import note_action
    from fedi.models import note_id_of

    for label, needs_action in (("FediActivity", False), ("FediRemoteActivity", True)):
        model = apps.get_model("fedi", label)
        columns = ["object_id", "action"] if needs_action else ["object_id"]
        pending = []
        # The payloads are the weight; they are read a batch at a time and let
        # go of, rather than held all at once.
        for row in model.objects.only("id", "payload").iterator(chunk_size=BATCH):
            row.object_id = note_id_of(row.payload)
            if needs_action:
                obj = (
                    row.payload.get("object") if isinstance(row.payload, dict) else None
                )
                row.action = note_action(obj) if isinstance(obj, dict) else ""
            pending.append(row)
            if len(pending) >= BATCH:
                model.objects.bulk_update(pending, columns)
                pending = []
        if pending:
            model.objects.bulk_update(pending, columns)


class Migration(migrations.Migration):
    dependencies = [
        ("fedi", "0021_fediremotereview"),
    ]

    operations = [
        migrations.AddField(
            model_name="fediactivity",
            name="object_id",
            field=models.CharField(
                blank=True, db_index=True, default="", max_length=500
            ),
        ),
        migrations.AddField(
            model_name="fediremoteactivity",
            name="action",
            field=models.CharField(blank=True, default="", max_length=20),
        ),
        migrations.AddField(
            model_name="fediremoteactivity",
            name="object_id",
            field=models.CharField(
                blank=True, db_index=True, default="", max_length=500
            ),
        ),
        # Nothing to undo: going back drops the columns this filled.
        migrations.RunPython(_fill, migrations.RunPython.noop, elidable=True),
        migrations.AddIndex(
            model_name="fediactivity",
            index=models.Index(
                fields=["actor", "-created_at"], name="fedi_fediac_actor_i_99a17b_idx"
            ),
        ),
        migrations.AddIndex(
            model_name="fediremoteactivity",
            index=models.Index(
                fields=["remote_actor", "-created_at"],
                name="fedi_fedire_remote__826238_idx",
            ),
        ),
    ]
