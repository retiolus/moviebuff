from django.db import migrations
from django.db.models import Max

from fedi.utils import normalize_ap_id


def settle(apps, schema_editor):
    """Give every TV mark held the audience of the newest post about it.

    tv.0024 filled the column from whichever of a note's posts came first, which
    for an edited note is not the one that stands, and a mark was then read off
    the Note alone, though a peer may address only the activity around it. A
    mark whose post is not held is left as it was.
    """
    posts = apps.get_model("fedi", "FediRemoteActivity")
    newest = posts.objects.exclude(object_id="").values("object_id").annotate(last=Max("id"))
    standing = dict(
        posts.objects.filter(id__in=newest.values("last")).values_list("object_id", "audience")
    )
    marks = apps.get_model("tv", "FediRemoteTvReview")
    narrowed = [
        marks(pk=pk, audience=standing[key])
        for pk, ap_id, audience in marks.objects.values_list("pk", "ap_id", "audience")
        if (key := normalize_ap_id(ap_id)) in standing and standing[key] != audience
    ]
    marks.objects.bulk_update(narrowed, ["audience"], batch_size=500)


class Migration(migrations.Migration):
    dependencies = [
        ("tv", "0026_tvwatch_spoiler"),
        ("fedi", "0055_settle_whom_peer_posts_are_for"),
    ]

    operations = [
        migrations.RunPython(settle, migrations.RunPython.noop),
    ]
