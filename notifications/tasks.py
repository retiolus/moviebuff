"""Getting a notification to a device that is not looking at the page.

Two tries five minutes apart (a late push is stale); dropped if the member is on the site by then.
"""

from __future__ import annotations

from celery import shared_task
from celery.exceptions import Retry
from django.conf import settings
from django.utils import timezone

from connectors import webpush
from moviebuff.logs import log_evt
from users.models import HIDDEN_RESTRICTIONS

from .models import Notification, PushDevice
from .presence import in_view
from .push import payload_for, push_contact, wanted

MAX_RETRY = 2
RETRY_DELAY = 300
# Long enough for a page in view to have asked for its counts twice.
PUSH_DELAY = 30


def _suspended(row: Notification) -> bool:
    """Say whether the notification is for a member nobody may reach."""
    profile = getattr(row.recipient, "userprofile", None)
    return profile is not None and profile.restriction in HIDDEN_RESTRICTIONS


def _already_told(row: Notification) -> bool:
    """Say whether the member has seen this on the site, or is there to see it.

    Or whether there is nothing left to tell: an alert another staff member dealt with meanwhile.
    """
    if row.handled_at is not None or row.read_at is not None or in_view(row.recipient_id):
        return True
    profile = getattr(row.recipient, "userprofile", None)
    seen = getattr(profile, "notifications_seen_at", None)
    return seen is not None and seen >= row.created_at


def wake_devices(notification_id: int) -> int:
    """Hand a notification to every device its member is on. Returns how many.

    Called once the row is committed: a rolled-back delivery must not have rung a phone.
    """
    if not settings.WEBPUSH_ENABLED:
        return 0
    row = (
        Notification.objects.filter(pk=notification_id)
        .select_related("recipient", "recipient__userprofile")
        .first()
    )
    if row is None or _suspended(row) or not wanted(row):
        return 0
    devices = list(PushDevice.objects.filter(user=row.recipient_id).values_list("pk", flat=True))
    for device_id in devices:
        _queue(deliver_push, notification_id, device_id, countdown=PUSH_DELAY)
    if devices:
        log_evt("push.queued", kind=row.kind, devices=len(devices), user=row.recipient_id)
    return len(devices)


def _queue(task, *args, countdown: int) -> None:
    """Run through the broker, or say so in the log when there is none to run through."""
    try:
        task.apply_async(args, countdown=countdown)
    except Exception as exc:  # pragma: no cover - broker outage
        log_evt("push.enqueue.failed", error_class=type(exc).__name__, error_msg=str(exc))


@shared_task(bind=True, max_retries=MAX_RETRY)
def deliver_push(self, notification_id, device_id):
    """Put one notification on one device. Returns whether it was taken."""
    if not settings.WEBPUSH_ENABLED:
        return False
    row = (
        Notification.objects.filter(pk=notification_id)
        .select_related("recipient", "recipient__userprofile")
        .first()
    )
    device = PushDevice.objects.filter(pk=device_id).first()
    # Either may have gone since queueing: the post was deleted, or its service dropped the device.
    if row is None or device is None or _suspended(row):
        return False
    if _already_told(row):
        log_evt("push.held", kind=row.kind, device_id=device.pk, user=row.recipient_id)
        return False

    try:
        sent = webpush.deliver(
            endpoint=device.endpoint,
            p256dh=device.p256dh,
            auth=device.auth,
            payload=payload_for(row),
            private_key=settings.WEBPUSH_PRIVATE_KEY,
            contact=push_contact(),
            ttl=settings.WEBPUSH_TTL,
        )
    except Retry:  # pragma: no cover - nothing below retries, kept for the next hand
        raise

    if sent.ok:
        device.last_sent_at = timezone.now()
        device.last_error = ""
        device.save(update_fields=["last_sent_at", "last_error"])
        log_evt("push.sent", kind=row.kind, device_id=device.pk, http_status=sent.status)
        return True

    if sent.gone:
        # The browser is gone; nothing sweeps this table: writing is how it is found.
        device.delete()
        log_evt("push.device.gone", device_id=device_id, http_status=sent.status, gone=True)
        return False

    device.last_error = sent.error[:500]
    device.save(update_fields=["last_error"])
    if self.request.retries >= MAX_RETRY:
        log_evt(
            "push.failed",
            kind=row.kind,
            device_id=device.pk,
            http_status=sent.status,
            error_msg=sent.error[:200],
            retry_count=self.request.retries,
        )
        return False
    raise self.retry(countdown=RETRY_DELAY)


@shared_task
def forget_handled_alerts() -> int:
    """Drop the staff's alerts dealt with a week ago; see :func:`services.forget_handled_alerts`."""
    from .services import forget_handled_alerts as forget

    return forget()
