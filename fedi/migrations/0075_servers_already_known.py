from urllib.parse import urlsplit

from django.conf import settings
from django.db import migrations
from django.db.models import Min


def fill(apps, schema_editor):
    """Give every server this one already holds accounts or answers of its record.

    Dated by the first row that names it, which is the earliest it is known to
    have been seen.
    """
    FediRemoteActor = apps.get_model("fedi", "FediRemoteActor")
    FediReply = apps.get_model("fedi", "FediReply")
    FediServer = apps.get_model("fedi", "FediServer")
    ours = (urlsplit(settings.ACTIVITYPUB_DOMAIN).hostname or "").lower()
    first = {}
    for model, field in ((FediRemoteActor, "server"), (FediReply, "author_server")):
        rows = (
            model.objects.exclude(**{field: ""})
            .order_by()
            .values(field)
            .annotate(first=Min("created_at"))
        )
        for row in rows:
            host = row[field]
            if host != ours and (host not in first or row["first"] < first[host]):
                first[host] = row["first"]
    FediServer.objects.bulk_create(
        [FediServer(host=host, first_seen_at=when) for host, when in first.items()],
        ignore_conflicts=True,
    )


class Migration(migrations.Migration):
    dependencies = [("fedi", "0074_servers_and_block_options")]

    operations = [migrations.RunPython(fill, migrations.RunPython.noop)]
