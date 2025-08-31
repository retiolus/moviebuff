from django.core.management.base import BaseCommand
from django.utils import timezone

from fedi.models import FediDelivery
from fedi.utils import post_activity
from moviebuff.logs import log_evt

BACKOFF = [0, 60, 300, 900, 3600, 21600]


class Command(BaseCommand):
    help = "Deliver queued ActivityPub activities"

    def handle(self, *args, **options):
        now = timezone.now()
        deliveries = FediDelivery.objects.filter(status=FediDelivery.QUEUED)
        for delivery in deliveries:
            delay = BACKOFF[min(delivery.retry_count, len(BACKOFF) - 1)]
            elapsed = (now - delivery.updated_at).total_seconds()
            if elapsed < delay:
                continue
            follower = delivery.follower
            url = follower.shared_inbox or follower.inbox
            if not url:
                delivery.status = FediDelivery.FAILED
                delivery.last_error = "No inbox"
                delivery.save()
                log_evt(
                    "delivery.failed",
                    follower_id=follower.id,
                    status=delivery.last_http_status,
                    retry_count=delivery.retry_count,
                    error=delivery.last_error,
                )
                continue
            try:
                resp = post_activity(delivery.activity.actor, url, delivery.activity.payload)
                delivery.last_http_status = resp.status_code
                if 200 <= resp.status_code < 300:
                    delivery.status = FediDelivery.SENT
                    delivery.last_error = ""
                else:
                    delivery.retry_count += 1
                    delivery.last_error = resp.text
                    if delivery.retry_count >= len(BACKOFF):
                        delivery.status = FediDelivery.FAILED
            except Exception as exc:
                delivery.retry_count += 1
                delivery.last_error = str(exc)
                if delivery.retry_count >= len(BACKOFF):
                    delivery.status = FediDelivery.FAILED
            delivery.save()
            evt = (
                "delivery.sent"
                if delivery.status == FediDelivery.SENT
                else "delivery.failed"
            )
            log_evt(
                evt,
                follower_id=follower.id,
                status=delivery.last_http_status,
                retry_count=delivery.retry_count,
                error=delivery.last_error,
            )

