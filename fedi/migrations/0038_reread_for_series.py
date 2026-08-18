"""Read the catalogue accounts again, now that a series resolves.

A mark about a season was stored with nothing behind it: only a film could be
resolved from a catalogue's own address, so a card about a series carried its
peer's title and sent whoever clicked it to somebody else's server, and no shelf
here could count it.

The reading is fixed and the marks are already stored, so they are asked for
once more — a mark stored a second time still resolves the work it names.

Safe to run again, and it costs one outbox read per catalogue account.
"""

from django.db import migrations


def forget_when_they_were_read(apps, schema_editor):
    RemoteActor = apps.get_model("fedi", "FediRemoteActor")
    RemoteActor.objects.filter(is_catalogue=True).update(last_synced_at=None, outbox_complete=False)


class Migration(migrations.Migration):
    dependencies = [
        ("fedi", "0037_reread_catalogue_peers"),
        ("tv", "0009_tvalias"),
    ]

    operations = [
        migrations.RunPython(forget_when_they_were_read, migrations.RunPython.noop),
    ]
