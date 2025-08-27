from django.db import migrations
from urllib.parse import urlparse

from fedi.utils import normalize_ap_id


def backfill(apps, schema_editor):
    FediRemoteState = apps.get_model("fedi", "FediRemoteState")
    FediReply = apps.get_model("fedi", "FediReply")
    FediFollower = apps.get_model("fedi", "FediFollower")

    for reply in FediReply.objects.all():
        iri = normalize_ap_id(reply.ap_id)
        host = urlparse(iri).hostname or ""
        FediRemoteState.objects.get_or_create(
            ap_id=iri, kind="reply", defaults={"host": host}
        )

    for follower in FediFollower.objects.all():
        iri = normalize_ap_id(follower.remote_actor_id)
        host = urlparse(iri).hostname or ""
        FediRemoteState.objects.get_or_create(
            ap_id=iri, kind="actor", defaults={"host": host}
        )


class Migration(migrations.Migration):
    dependencies = [
        ("fedi", "0010_fediremotestate"),
    ]

    operations = [migrations.RunPython(backfill, migrations.RunPython.noop)]
