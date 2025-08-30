from django.db import migrations

from fedi.utils import ensure_note_collections


def backfill(apps, schema_editor):
    """Populate missing ``likes``/``shares`` per ActivityPub §5.7–§5.8."""
    FediActivity = apps.get_model("fedi", "FediActivity")
    for activity in FediActivity.objects.all():
        ensure_note_collections(activity)


class Migration(migrations.Migration):
    dependencies = [
        ("fedi", "0012_fedilike_fedishare"),
    ]

    operations = [migrations.RunPython(backfill, migrations.RunPython.noop)]
