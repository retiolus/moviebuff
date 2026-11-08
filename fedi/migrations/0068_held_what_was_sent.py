from django.db import migrations

from fedi.models import server_of

BATCH = 2000


def held_what_was_sent(apps, schema_editor):
    """Count a server as holding the activity once a send of it landed there.

    Only a ``sent`` row says so. A row ``failed`` or ``queued`` now may have
    reached its follower with an earlier version of the post, and that is not
    known: the follower's next change arrives as a ``Create``, which a server
    holding the post ignores, costing it that one edit.
    """
    delivery = apps.get_model("fedi", "FediDelivery")
    reach = apps.get_model("fedi", "FediReach")
    landed = (
        delivery.objects.filter(status="sent")
        .values_list("activity_id", "follower__remote_actor_id")
        .distinct()
        .order_by()
    )
    batch = set()
    for activity_id, remote_actor_id in landed.iterator(chunk_size=BATCH):
        batch.add((activity_id, server_of(remote_actor_id)))
        if len(batch) >= BATCH:
            _keep(reach, batch)
            batch = set()
    _keep(reach, batch)


def _keep(reach, pairs):
    reach.objects.bulk_create(
        [reach(activity_id=activity_id, server=server) for activity_id, server in pairs],
        ignore_conflicts=True,
    )


class Migration(migrations.Migration):
    dependencies = [("fedi", "0067_reach_outlives_the_follower")]

    operations = [migrations.RunPython(held_what_was_sent, migrations.RunPython.noop)]
