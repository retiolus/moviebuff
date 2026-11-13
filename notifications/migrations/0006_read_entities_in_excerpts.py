from html import unescape

from django.db import migrations

# The words an answer or a mention carried were kept with their entities still
# written out, so a list showed "it&#x27;s". Read once, as a reader saw them.
WORDED_KINDS = ("reply", "mention")
ENTITY = r"&(#[0-9]+|#[xX][0-9a-fA-F]+|[a-zA-Z][a-zA-Z0-9]*);"


def read_entities(apps, schema_editor):
    Notification = apps.get_model("notifications", "Notification")
    rows = Notification.objects.filter(kind__in=WORDED_KINDS, subject_text__regex=ENTITY)
    for row in rows.only("pk", "subject_text"):
        Notification.objects.filter(pk=row.pk).update(subject_text=unescape(row.subject_text))


class Migration(migrations.Migration):
    dependencies = [
        ("notifications", "0005_unplaced_titles_to_sort"),
    ]

    operations = [
        migrations.RunPython(read_entities, migrations.RunPython.noop),
    ]
