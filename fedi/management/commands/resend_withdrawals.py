"""Send the withdrawals the fanout swallowed while it was reading them as records.

``enqueue_fanout`` used to drop every activity an import had written, and a
``Delete`` left through that same door. So an entry taken back off an imported
shelf kept its note standing on every server that had walked the outbox: the
record here said the film was gone, the copy over there said it was not, and
nothing in the protocol was ever going to come along and settle it. The fanout
lets a withdrawal through now. What it swallowed before that is still sitting in
the table, delivered to nobody, and only a pass like this one will move it.

The repair was done by hand once, on the four notes found standing on the server
that mirrors this one. This is that intervention with the query written down: a
row is picked out by the mark the bug left on it — a withdrawal, written during
an import, without one delivery to its name — and handed back to the fanout.
Saying what it found is all the command does on its own; ``--send`` is what puts
anything on the wire, because these post to real inboxes on behalf of activities
months old.

Running it twice is safe by construction rather than by promise: the fanout
writes a delivery row per follower, and a row with deliveries is no longer a row
this finds.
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
                # The mark the bug leaves. A withdrawal that reached somebody has
                # a row per follower it reached, so one row is enough to say this
                # is not a swallowed one — and it is what stops a second run
                # sending anything the first already sent.
                deliveries__isnull=True,
                # Nobody to tell, nothing to repair: an account whose followers
                # have all gone has no copy of the note left out there to take
                # back, and listing it would only be noise.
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
