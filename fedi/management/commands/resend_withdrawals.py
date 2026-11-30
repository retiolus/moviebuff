"""Send the withdrawals the fanout swallowed while it read them as import records.

Without ``--send`` it only reports; it picks import-written withdrawals with no delivery.
"""

import json

from django.core.management.base import BaseCommand, CommandParser

from fedi.models import FediActivity, FediFollower
from fedi.utils import WITHDRAWALS, enqueue_fanout
from moviebuff.logs import log_evt


class Command(BaseCommand):
    help = (
        "List the withdrawals written by an import that reached no follower, and "
        "with --send hand them back to the fanout."
    )

    def add_arguments(self, parser: CommandParser) -> None:
        parser.add_argument("--limit", type=int, default=200, help="Most withdrawals to read")
        parser.add_argument("--actor", default="", help="Only this member's withdrawals")
        parser.add_argument(
            "--send",
            action="store_true",
            help="Put them on the wire. Without it the command only says what it found",
        )

    def handle(self, *args, **opts):
        swallowed = (
            FediActivity.objects.filter(
                type__in=WITHDRAWALS,
                backfilled=True,
                # The mark the bug leaves; a row with deliveries is not a swallowed one, which stops
                # a second run resending.
                deliveries__isnull=True,
                # Nobody to tell, nothing to repair.
                actor__followers__state=FediFollower.ACCEPTED,
            )
            .select_related("actor__user")
            .distinct()
            .order_by("id")
        )
        if opts["actor"]:
            swallowed = swallowed.filter(actor__user__username=opts["actor"])

        found = []
        for activity in swallowed[: opts["limit"]]:
            row = {
                "activity": activity.id,
                "ap_id": activity.ap_id,
                "type": activity.type,
                "actor": activity.actor.user.username,
                "object": activity.object_id,
                "written": activity.created_at.isoformat(),
                "deliveries": 0,
            }
            found.append(row)
            if not opts["send"]:
                continue
            row["deliveries"] = enqueue_fanout(activity)
            log_evt(
                "withdrawal.resent",
                activity_id=activity.id,
                ap_id=activity.ap_id,
                deliveries=row["deliveries"],
            )

        self.stdout.write(
            json.dumps({"sent": opts["send"], "count": len(found), "withdrawals": found})
        )
