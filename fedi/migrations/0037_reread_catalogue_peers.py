"""Read again the accounts whose films could not have been resolved.

Every catalogue entry this server went to look at was asked for in a way the
catalogue that serves it does not recognise, and came back as a web page — so a
mark from one was stored with the film it is about left unresolved: no poster,
no title, no page here, and nothing on the shelves the account's page draws.

The fetch is fixed. What is already stored is not: a mark is only ever filed as
it arrives, and these have arrived. Forgetting when the account was last read is
what asks for them again — the next look at it re-reads the top of its outbox,
and storing a mark that is already stored still resolves the work it names.

Safe to run again. It costs one outbox read per catalogue account, which is what
looking at such an account costs anyway.
"""

from django.db import migrations


def forget_when_they_were_read(apps, schema_editor):
    RemoteActor = apps.get_model("fedi", "FediRemoteActor")
    RemoteActor.objects.filter(is_catalogue=True).update(last_synced_at=None, outbox_complete=False)


class Migration(migrations.Migration):
    dependencies = [
        ("fedi", "0036_reprobe_peers_for_a_catalogue"),
    ]

    operations = [
        # Nothing to undo: what it clears is written again by the next read.
        migrations.RunPython(forget_when_they_were_read, migrations.RunPython.noop),
    ]
