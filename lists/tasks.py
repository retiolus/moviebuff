"""What the lists app does on a clock."""

import logging

from celery import shared_task
from django.conf import settings
from django.utils import timezone

from .selectors import lists_due
from .services import PUBLISHED, QUIET, list_publish

logger = logging.getLogger(__name__)

# Lists one sweep writes; the rest are due at the next, oldest change first.
SWEEP_LIMIT = 200


@shared_task
def publish_quiet_lists(limit: int | None = SWEEP_LIMIT) -> int:
    """Publish every list that changed and has been still for ``QUIET``.

    On a clock, not queued by the write: a burst publishes once and a lost message only delays.
    """
    if not settings.ACTIVITYPUB_ENABLED:
        return 0
    now = timezone.now()
    published = 0
    for list_id in lists_due(now=now, quiet=QUIET, limit=limit):
        try:
            published += list_publish(list_id=list_id, now=now) == PUBLISHED
        except Exception:
            # One list that cannot be written must not hold back every list behind it.
            logger.exception("lists.publish.failed list_id=%s", list_id)
    return published
