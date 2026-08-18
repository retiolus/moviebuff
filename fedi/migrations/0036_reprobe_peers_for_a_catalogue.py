"""Ask again about the accounts that were classed before a catalogue counted.

Which servers this one reads was, until the migration before this, the same
question as which servers run MovieBuff. Every other account was therefore
filed as one whose posts are not marks — a catalogue's among them — and the
answer was remembered: a profile is only asked about again once its refresh has
aged out, and until then the page keeps saying the account has nothing to show.

Forgetting when they were last asked is the whole of the fix. The next time one
of those accounts is looked at, its server is asked what it runs, and one that
keeps a catalogue has its marks read from there on. Accounts already known to
publish marks are left alone: they were classed by a rule that has not changed.

Safe to run again, and it costs a profile refresh apiece, not a history.
"""

from django.db import migrations


def forget_when_they_were_asked(apps, schema_editor):
    RemoteActor = apps.get_model("fedi", "FediRemoteActor")
    RemoteActor.objects.filter(is_moviebuff=False, is_catalogue=False).update(last_synced_at=None)


class Migration(migrations.Migration):
    dependencies = [
        ("fedi", "0035_fediremoteactor_is_catalogue"),
    ]

    operations = [
        # Nothing to undo: the column it clears is filled again by the next
        # refresh, which is what this asks for in the first place.
        migrations.RunPython(forget_when_they_were_asked, migrations.RunPython.noop),
    ]
