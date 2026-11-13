import json

from django.core.management.base import BaseCommand

from fedi.models import FediFollower, FediFollowing, FediRemoteActor
from fedi.services.remote_sync import remote_actor_for
from fedi.utils_remote import is_local_iri


class Command(BaseCommand):
    help = (
        "Keep a row for every account elsewhere that follows a member or that a member "
        "follows and that this server has never read, so the account search finds it."
    )

    def handle(self, *args, **opts):
        known = set(FediRemoteActor.objects.values_list("id", flat=True))
        followed = {
            *FediFollower.objects.values_list("remote_actor_id", flat=True),
            *FediFollowing.objects.values_list("remote_actor_id", flat=True),
        }
        wanted = sorted(
            actor_id for actor_id in followed - known if actor_id and not is_local_iri(actor_id)
        )
        remembered = sum(remote_actor_for(actor_id) is not None for actor_id in wanted)
        self.stdout.write(
            json.dumps({"remembered": remembered, "not_remembered": len(wanted) - remembered})
        )
