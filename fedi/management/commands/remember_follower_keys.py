import json

from django.core.management.base import BaseCommand, CommandParser

from fedi.keys import remember_published_key
from fedi.models import FediFollower, FediRemoteKey
from fedi.utils import HttpSignatureError, fetch_actor


class Command(BaseCommand):
    help = (
        "Learn the key of every accepted follower whose key is not held yet, so their "
        "servers can read posts for followers by a signed GET."
    )

    def add_arguments(self, parser: CommandParser) -> None:
        parser.add_argument(
            "--limit", type=int, default=0, help="Most followers to look up (all by default)"
        )

    def handle(self, *args, **opts):
        owners = FediRemoteKey.objects.values_list("owner", flat=True)
        held = {owner.rstrip("/") for owner in owners}
        wanted = []
        for actor_id in (
            FediFollower.objects.filter(state=FediFollower.ACCEPTED)
            .values_list("remote_actor_id", flat=True)
            .distinct()
        ):
            if actor_id.rstrip("/") not in held and actor_id not in wanted:
                wanted.append(actor_id)
        learned = failed = 0
        asked = wanted[: opts["limit"]] if opts["limit"] else wanted
        for actor_id in asked:
            try:
                document = fetch_actor(actor_id)
            except HttpSignatureError:
                failed += 1
                continue
            if remember_published_key(actor_id, document):
                learned += 1
            else:
                failed += 1
        left = len(wanted) - len(asked)
        self.stdout.write(json.dumps({"learned": learned, "failed": failed, "left": left}))
