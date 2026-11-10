from django.contrib.postgres.operations import AddIndexConcurrently
from django.db import migrations, models


class Migration(migrations.Migration):
    # The inbox table is never pruned: an index built with a lock would turn away
    # every delivery for as long as it takes.
    atomic = False

    dependencies = [
        ("fedi", "0078_spam_hold_and_hidden_tags"),
    ]

    operations = [
        migrations.AddField(
            model_name="fediinboxactivity",
            name="held_note_id",
            field=models.CharField(blank=True, db_default="", default="", max_length=500),
        ),
        migrations.AddField(
            model_name="fediinboxactivity",
            name="held_sender",
            field=models.CharField(blank=True, db_default="", default="", max_length=500),
        ),
        AddIndexConcurrently(
            model_name="fediinboxactivity",
            index=models.Index(
                fields=["held_sender", "held_note_id", "status"], name="fedi_inbox_held_note_idx"
            ),
        ),
    ]
