"""Give the peers' reviews already filed the warning their notes carried.

Read off the newest copy held of each note that ever carried one, so a warning
its author lifted in a later edit stays lifted. The reading is spelled out here
rather than imported, as a migration has to keep doing what it did.
"""

from html import unescape

from django.core.exceptions import SuspiciousOperation
from django.db import migrations
from django.utils.html import strip_tags
from django.utils.text import Truncator

WARNING_CHARS = 200
MARKUP_MAX_CHARS = 12_000


def _warning(obj):
    summary = obj.get("summary")
    if not isinstance(summary, str):
        return ""
    try:
        text = strip_tags(summary[:MARKUP_MAX_CHARS])
    except (SuspiciousOperation, ValueError):
        return ""
    return Truncator(" ".join(unescape(text).split())).chars(WARNING_CHARS)


def backfill(apps, schema_editor):
    Activity = apps.get_model("fedi", "FediRemoteActivity")
    reviews = (
        apps.get_model("fedi", "FediRemoteReview"),
        apps.get_model("tv", "FediRemoteTvReview"),
    )
    warned = (
        # Mastodon sends a null or empty summary on nearly every note.
        Activity.objects.filter(payload__object__has_key="summary")
        .exclude(payload__object__summary=None)
        .exclude(payload__object__summary="")
        .exclude(object_id="")
        .values_list("object_id", flat=True)
    )
    newest = (
        Activity.objects.filter(object_id__in=warned)
        .order_by("object_id", "-pk")
        .distinct("object_id")
        .values_list("payload", flat=True)
    )
    for payload in newest.iterator():
        obj = payload.get("object") if isinstance(payload, dict) else None
        if not isinstance(obj, dict) or not isinstance(obj.get("id"), str):
            continue
        warning = _warning(obj)
        if warning:
            for review in reviews:
                review.objects.filter(ap_id=obj["id"]).update(warning=warning)


class Migration(migrations.Migration):
    dependencies = [
        ("fedi", "0080_remote_review_warning"),
        ("tv", "0034_remote_review_warning"),
    ]

    operations = [migrations.RunPython(backfill, migrations.RunPython.noop)]
