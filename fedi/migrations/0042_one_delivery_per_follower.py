"""Leave one delivery row per activity and follower, then let the database say so."""

from django.db import migrations, models

# The status of a row that actually went out. Written here rather than read off
# the model, which a migration must not depend on.
SENT = "sent"


def drop_twin_deliveries(apps, schema_editor):
    """Keep the row that tells the truth about each pair and delete the rest.

    A pair that was ever delivered has a ``sent`` row, and that is the one kept
    whatever came after it: the peer has the post, and a re-drive on the word of
    a twin left behind ``queued`` would send it a second time. With nothing
    sent, the newest row is the one the last fanout wrote.
    """
    FediDelivery = apps.get_model("fedi", "FediDelivery")
    pairs = list(
        FediDelivery.objects.values("activity_id", "follower_id")
        .annotate(rows=models.Count("id"))
        .filter(rows__gt=1)
        .values_list("activity_id", "follower_id")
    )
    for activity_id, follower_id in pairs:
        rows = list(
            FediDelivery.objects.filter(
                activity_id=activity_id, follower_id=follower_id
            ).order_by("id")
        )
        kept = next((row for row in reversed(rows) if row.status == SENT), rows[-1])
        FediDelivery.objects.filter(
            activity_id=activity_id, follower_id=follower_id
        ).exclude(pk=kept.pk).delete()


class Migration(migrations.Migration):
    dependencies = [
        ("fedi", "0041_refile_marks_by_their_series"),
    ]

    operations = [
        migrations.RunPython(drop_twin_deliveries, migrations.RunPython.noop),
        migrations.AddConstraint(
            model_name="fedidelivery",
            constraint=models.UniqueConstraint(
                fields=("activity", "follower"), name="fedi_delivery_unique_per_follower"
            ),
        ),
    ]
