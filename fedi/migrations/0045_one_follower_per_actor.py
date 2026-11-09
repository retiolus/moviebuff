"""Leave one follower row per account and peer, then let the database say so."""

from django.db import migrations, models

# States, written here rather than read off the model, which a migration must
# not depend on.
PENDING = "pending"
SENT = "sent"

# What the survivor takes from a row going away when it has nothing of its own
# there: an inbox is what a delivery is dialled at, and the other two are what
# the followers list draws.
INHERITED = ("inbox", "shared_inbox", "display_name", "avatar_url")


def _rank(row):
    """How much a row deserves to be the one kept, best last.

    The last word about this peer, because these rows are one peer's requests
    answered in order and the newest answer is the state they are actually in.
    A request still waiting for one loses to a request that has had one.
    """
    return (row.state != PENDING, row.updated_at, row.pk)


def _merge_deliveries(FediDelivery, kept, doomed):
    """Move a doomed row's deliveries onto the survivor, one per activity.

    They would otherwise be cascaded away with it, and a delivery that says the
    peer received something is the one record that stops it being sent again.
    Where both rows have one for the same activity, the same rule as
    ``fedi.0042``: a row that says it arrived beats one that does not.
    """
    for row in list(FediDelivery.objects.filter(follower_id=doomed.pk)):
        standing = FediDelivery.objects.filter(
            follower_id=kept.pk, activity_id=row.activity_id
        ).first()
        if standing is not None:
            if standing.status == SENT or row.status != SENT:
                continue
            standing.delete()
        row.follower_id = kept.pk
        row.save(update_fields=["follower"])


def drop_twin_followers(apps, schema_editor):
    """Keep the row that says where this peer stands, and what it was owed."""
    FediFollower = apps.get_model("fedi", "FediFollower")
    FediDelivery = apps.get_model("fedi", "FediDelivery")
    pairs = list(
        FediFollower.objects.values("actor_id", "remote_actor_id")
        .annotate(rows=models.Count("id"))
        .filter(rows__gt=1)
        .values_list("actor_id", "remote_actor_id")
    )
    for actor_id, remote_actor_id in pairs:
        rows = list(
            FediFollower.objects.filter(actor_id=actor_id, remote_actor_id=remote_actor_id)
        )
        rows.sort(key=_rank)
        kept = rows[-1]
        filled = []
        for field in INHERITED:
            if getattr(kept, field):
                continue
            found = next((getattr(row, field) for row in rows if getattr(row, field)), "")
            if found:
                setattr(kept, field, found)
                filled.append(field)
        if filled:
            kept.save(update_fields=filled)
        for doomed in rows[:-1]:
            _merge_deliveries(FediDelivery, kept, doomed)
            doomed.delete()
    # A deleted follower leaves its foreign-key checks deferred to the commit, and
    # PostgreSQL refuses to add the constraint below to a table with checks pending.
    schema_editor.execute("SET CONSTRAINTS ALL IMMEDIATE")


class Migration(migrations.Migration):
    dependencies = [
        ("fedi", "0044_a_farewell_that_outlives_the_account"),
    ]

    operations = [
        migrations.RunPython(drop_twin_followers, migrations.RunPython.noop),
        migrations.AddConstraint(
            model_name="fedifollower",
            constraint=models.UniqueConstraint(
                fields=("actor", "remote_actor_id"), name="fedi_follower_unique_per_actor"
            ),
        ),
    ]
