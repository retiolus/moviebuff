"""Getting a notification to a device that is not looking at the page.

Out of band, because it is a request to somebody else's server and nothing here
waits on one of those. Short-tempered on purpose: two tries five minutes apart,
the budget ``connections`` settled on, and not the eight-over-an-hour the
federation gives a delivery. A push service that is not answering now will not
be worth reaching in an hour either — what it would carry has gone stale, and
the page still holds every word of it.

One task per device rather than one per notification: a phone whose service is
down must not hold up the desk next to it.

Held half a minute first, and dropped if by then the member is on the site or
has opened the list: the page has already told them, and a phone ringing about
what is on the screen in front of them is noise.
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
from .push import payload_for, push_contact

MAX_RETRY = 2
RETRY_DELAY = 300
# Long enough for a page in view to have asked for its counts twice.
PUSH_DELAY = 30

# Which switch on the profile governs which kind. Written out rather than
# derived from the name, because a typo in a name that is derived is a kind
# that silently stops pushing and nothing says so.
SWITCH_FOR = {
    Notification.FOLLOW: "push_on_follow",
    # Somebody asking is somebody following, held at the door.
    Notification.REQUEST: "push_on_follow",
    Notification.ACCEPT: "push_on_accept",
    Notification.LIKE: "push_on_like",
    Notification.BOOST: "push_on_boost",
    Notification.REPLY: "push_on_reply",
    Notification.MENTION: "push_on_mention",
    # One switch for everything the server says about the member's account.
    Notification.DECISION: "push_on_moderation",
    Notification.OUTCOME: "push_on_moderation",
    Notification.APPEAL: "push_on_moderation",
    Notification.EXPORT: "push_on_moderation",
    Notification.UNPLACED: "push_on_unplaced",
}


def wanted(row: Notification) -> bool:
    """Say whether this member asked to be interrupted for this kind of thing."""
    switch = SWITCH_FOR.get(row.kind)
    # Answered before the member is looked at: a kind nothing maps to is one
    # nobody has a switch for, and reading a switch that does not exist off a
    # profile is how a new kind would quietly start pushing to everybody.
    if switch is None:
        return False
    profile = getattr(row.recipient, "userprofile", None)
    return bool(profile and getattr(profile, switch, False))


def _suspended(row: Notification) -> bool:
    """Say whether the notification is for a member nobody may reach."""
    profile = getattr(row.recipient, "userprofile", None)
    return profile is not None and profile.restriction in HIDDEN_RESTRICTIONS


def _already_told(row: Notification) -> bool:
    """Say whether the member has seen this on the site, or is there to see it."""
    if in_view(row.recipient_id):
        return True
    profile = getattr(row.recipient, "userprofile", None)
    seen = getattr(profile, "notifications_seen_at", None)
    return seen is not None and seen >= row.created_at


def wake_devices(notification_id: int) -> int:
    """Hand a notification to every device its member is on. Returns how many.

    Called once the row is committed, never before: a delivery that rolled back
    would otherwise have already rung a phone about something that does not
    exist.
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
    # Either may have gone between the queueing and the running — a notification
    # is dropped when the post it is about is deleted, and a device is dropped
    # the first time its service says so.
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
        # The browser behind this address no longer exists. Nothing sweeps this
        # table on a schedule; writing to a device is the only way anybody ever
        # finds out, so the discovery is acted on here or never.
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
