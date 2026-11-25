"""Stand the notes backfilled before ``stands_at`` existed on the day they say was seen."""

import datetime

from django.db import migrations
from django.utils.dateparse import parse_date, parse_datetime

BATCH = 500


def _seen_at(payload):
    """The moment a stored note says its title was seen, read as ``fedi.cards.note_seen_at``."""
    obj = payload.get("object") if isinstance(payload, dict) else None
    raw = obj.get("startTime") if isinstance(obj, dict) else None
    if not isinstance(raw, str) or not raw:
        return None
    try:
        moment = parse_datetime(raw)
        if moment is not None and moment.tzinfo is not None:
            return moment
        day = moment.date() if moment is not None else parse_date(raw)
    except ValueError:
        return None
    if day is None:
        return None
    return datetime.datetime.combine(day, datetime.time.min, tzinfo=datetime.UTC)


def stand_where_seen(apps, schema_editor):
    FediActivity = apps.get_model("fedi", "FediActivity")
    rows = FediActivity.objects.filter(
        backfilled=True, stands_at__isnull=True, payload__object__startTime__isnull=False
    ).only("id", "payload")
    dated = []
    for row in rows.iterator(chunk_size=BATCH):
        row.stands_at = _seen_at(row.payload)
        if row.stands_at is not None:
            dated.append(row)
        if len(dated) >= BATCH:
            FediActivity.objects.bulk_update(dated, ["stands_at"])
            dated = []
    FediActivity.objects.bulk_update(dated, ["stands_at"])


class Migration(migrations.Migration):

    dependencies = [
        ("fedi", "0084_activity_stands_at"),
    ]

    operations = [
        migrations.RunPython(stand_where_seen, migrations.RunPython.noop),
    ]
