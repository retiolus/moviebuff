"""Put back on the wire what a peer never received."""

import json
from datetime import timedelta

from django.core.management.base import BaseCommand, CommandParser
from django.db.models import Exists, OuterRef
from django.utils import timezone

from fedi.models import FediDelivery
from fedi.tasks import deliver_activity
from moviebuff.logs import log_evt

# A queued row this old has no task behind it any more: the worker that held its
# retry was restarted, or the broker lost the message.
STALE_AFTER_MINUTES = 90


class Command(BaseCommand):
    help = (
        "Re-queue deliveries a peer never acknowledged: the ones that gave up, "
        "and the ones still marked queued with nothing left to run them."
    )

    def add_arguments(self, parser: CommandParser) -> None:
        parser.add_argument(
            "--stale-after",
            type=int,
            default=STALE_AFTER_MINUTES,
            help="Minutes without an update before a queued delivery is stranded",
        )
        parser.add_argument("--limit", type=int, default=200, help="Most deliveries to re-queue")
        parser.add_argument(
            "--host",
            default="",
            help="Only deliveries whose target inbox is on this host",
        )
        parser.add_argument(
            "--dry-run",
            action="store_true",
            help="Say what would be re-queued and change nothing",
        )

    def handle(self, *args, **opts):
        stranded_before = timezone.now() - timedelta(minutes=opts["stale_after"])
        deliveries = FediDelivery.objects.filter(
            status__in=[FediDelivery.FAILED, FediDelivery.QUEUED],
            updated_at__lt=stranded_before,
        ).select_related("follower")
        # More than one row can exist for the same activity and follower, and
        # only the first is ever updated: the rest sit queued for ever, looking
        # exactly like a post that never went out. Re-sending on their word
        # would deliver again what the peer already has.
        delivered = FediDelivery.objects.filter(
            activity_id=OuterRef("activity_id"),
            follower_id=OuterRef("follower_id"),
            status=FediDelivery.SENT,
        )
        deliveries = deliveries.exclude(Exists(delivered))
        if opts["host"]:
            deliveries = deliveries.filter(follower__remote_actor_id__contains=opts["host"])
        deliveries = deliveries.order_by("id")[: opts["limit"]]

        requeued = []
        for delivery in deliveries:
            requeued.append(
                {
                    "delivery": delivery.id,
                    "activity": delivery.activity_id,
                    "follower": delivery.follower_id,
                    "was": delivery.status,
                    "tries": delivery.retry_count,
                    "error": delivery.last_error[:120],
                }
            )
            if opts["dry_run"]:
                continue
            # A fresh count, so a re-drive gets a whole window rather than one
            # attempt against a counter that is already spent.
            delivery.status = FediDelivery.QUEUED
            delivery.retry_count = 0
            delivery.next_backoff_s = None
            delivery.save(update_fields=["status", "retry_count", "next_backoff_s"])
            # This row and no other: re-driving the pile and writing the answer
            # onto whichever row came first is what stranded these to begin with.
            deliver_activity.delay(delivery.activity_id, delivery.follower_id, delivery.id)
            log_evt(
                "delivery.redriven",
                delivery_id=delivery.id,
                activity_id=delivery.activity_id,
                follower_id=delivery.follower_id,
            )

        self.stdout.write(
            json.dumps(
                {
                    "dry_run": opts["dry_run"],
                    "count": len(requeued),
                    "deliveries": requeued,
                }
            )
        )
