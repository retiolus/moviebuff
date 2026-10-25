"""Name the server of every account and answer already held, the way a save does.

Not atomic: each batch commits on its own, so the inbox and the workers writing
to the same tables wait for five hundred rows at a time and never for all of
them. A run cut short is finished by running it again.
"""

from urllib.parse import urlsplit

import idna
from django.db import migrations

BATCH = 500


def _ascii_label(label):
    try:
        return idna.encode(label).decode("ascii") if label else label
    except idna.IDNAError:
        return label


def _server_of(address):
    try:
        host = (urlsplit(address or "").hostname or "").strip()
    except ValueError:
        return ""
    try:
        host = idna.uts46_remap(host, std3_rules=False, transitional=False)
    except idna.IDNAError:
        host = host.lower()
        for stop in ("\u3002", "\uff0e", "\uff61"):
            host = host.replace(stop, ".")
    return ".".join(_ascii_label(label) for label in host.split(".")).rstrip(".")


def _fill(model, address, server):
    changed = []
    rows = model.objects.order_by().only("pk", address, server)
    for row in rows.iterator(chunk_size=BATCH):
        name = _server_of(getattr(row, address))
        if getattr(row, server) != name:
            setattr(row, server, name)
            changed.append(row)
        if len(changed) >= BATCH:
            model.objects.bulk_update(changed, [server])
            changed = []
    model.objects.bulk_update(changed, [server])


def fill(apps, schema_editor):
    _fill(apps.get_model("fedi", "FediRemoteActor"), "id", "server")
    _fill(apps.get_model("fedi", "FediReply"), "author_actor_id", "author_server")


class Migration(migrations.Migration):

    atomic = False

    dependencies = [
        ('fedi', '0065_server_names'),
    ]

    operations = [
        migrations.RunPython(fill, migrations.RunPython.noop),
    ]
