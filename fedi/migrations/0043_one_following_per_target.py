"""Leave one following row per account and target, then let the database say so."""

from django.db import migrations, models

# The state of a request the far side has answered. Written here rather than
# read off the model, which a migration must not depend on.
ACCEPTED = "accepted"


def _rank(row):
    """How much a row deserves to be the one kept, best last.

    An answered request beats an unanswered one — it is the state of the
    relationship, and the peer is the one who set it. Failing that, a row
    carrying the id of the Follow it sent beats one that never got that far,
    because an Undo has to name that id (ActivityPub §6.10).
    """
    return (row.state == ACCEPTED, bool(row.follow_ap_id), row.pk)


def drop_twin_followings(apps, schema_editor):
    """Keep one row per pair, and let it inherit a Follow id it lacks."""
    FediFollowing = apps.get_model("fedi", "FediFollowing")
    pairs = list(
        FediFollowing.objects.values("actor_id", "remote_actor_id")
        .annotate(rows=models.Count("id"))
        .filter(rows__gt=1)
        .values_list("actor_id", "remote_actor_id")
    )
    for actor_id, remote_actor_id in pairs:
        rows = list(
            FediFollowing.objects.filter(actor_id=actor_id, remote_actor_id=remote_actor_id)
        )
        rows.sort(key=_rank)
        kept = rows[-1]
        if not kept.follow_ap_id:
            inherited = next((row.follow_ap_id for row in rows if row.follow_ap_id), "")
            if inherited:
                kept.follow_ap_id = inherited
                kept.save(update_fields=["follow_ap_id"])
        FediFollowing.objects.filter(pk__in=[row.pk for row in rows[:-1]]).delete()


class Migration(migrations.Migration):
    dependencies = [
        ("fedi", "0042_one_delivery_per_follower"),
    ]

    operations = [
        migrations.RunPython(drop_twin_followings, migrations.RunPython.noop),
        migrations.AddConstraint(
            model_name="fedifollowing",
            constraint=models.UniqueConstraint(
                fields=("actor", "remote_actor_id"), name="fedi_following_unique_per_target"
            ),
        ),
    ]
