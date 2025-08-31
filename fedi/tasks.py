import time
import random
from datetime import timedelta
from urllib.parse import urlparse

from django.conf import settings
from django.utils import timezone
from celery import shared_task

from .models import FediActivity, FediFollower, FediDelivery
from .utils import post_activity, fetch_actor, HttpSignatureError
from .utils_actor import canonicalize_local_actor
from moviebuff.logs import log_evt


MAX_RETRY = getattr(settings, "FEDI_MAX_RETRY", 5)
BACKOFF_BASE = getattr(settings, "FEDI_BACKOFF_BASE", 2)
JITTER_MIN = 0.8
JITTER_MAX = 1.2


def _choose_target(f: FediFollower) -> str:
    return f.inbox or f.shared_inbox or ""


def _calc_backoff(retry_count: int) -> int:
    base = BACKOFF_BASE ** retry_count
    jitter = random.uniform(JITTER_MIN, JITTER_MAX)
    return max(1, int(round(base * jitter)))


@shared_task(bind=True, max_retries=MAX_RETRY)
def deliver_activity(self, activity_id, follower_id):
    """Livre l'activité au follower et met à jour ``FediDelivery``."""
    try:
        act = FediActivity.objects.select_related("actor", "actor__user").get(id=activity_id)
        fol = FediFollower.objects.get(id=follower_id)
        d = (
            FediDelivery.objects.filter(activity=act, follower=fol)
            .order_by("id")
            .first()
        )
        if d is None:
            d = FediDelivery.objects.create(activity=act, follower=fol)

        target = _choose_target(fol)
        if not target:
            try:
                data = fetch_actor(fol.remote_actor_id)
                inbox = data.get("inbox") or ""
                shared = data.get("endpoints", {}).get("sharedInbox", "")
                if inbox:
                    fol.inbox = inbox
                if shared:
                    fol.shared_inbox = shared
                fol.save(update_fields=["inbox", "shared_inbox"])
                target = _choose_target(fol)
            except HttpSignatureError:
                target = ""

        if not target:
            d.status = FediDelivery.FAILED
            d.last_error = "No inbox/sharedInbox"
            d.save(update_fields=["status", "last_error"])
            log_evt("delivery.skip.no_target", follower_id=fol.id)
            return False

        canonicalize_local_actor(act.actor, save=False)
        if act.type == "Accept":
            log_evt(
                "accept.send.attempt",
                follower_id=fol.id,
                target_inbox_url=target,
                timeout_s=10,
            )
        start = time.monotonic()
        resp = post_activity(act.actor, target, act.payload)
        elapsed_ms = int((time.monotonic() - start) * 1000)
        ok = bool(resp and 200 <= resp.status_code < 300)
        d.last_http_status = getattr(resp, "status_code", None)
        if ok:
            d.status = FediDelivery.SENT
            d.last_error = ""
            fol.last_http_status = d.last_http_status
            fol.save(update_fields=["last_http_status"])
            d.save(update_fields=["status", "last_http_status", "last_error"])
            if act.type == "Accept":
                log_evt(
                    "accept.send.result",
                    follower_id=fol.id,
                    status=d.last_http_status,
                    ok=ok,
                    elapsed_ms=elapsed_ms,
                    error_type=None,
                    error_message="",
                )
            log_evt(
                "delivery.sent",
                follower_id=fol.id,
                status=d.last_http_status,
                target=target,
            )
            return True
        else:
            d.retry_count += 1
            d.status = (
                FediDelivery.FAILED if d.retry_count >= MAX_RETRY else FediDelivery.QUEUED
            )
            d.last_error = (
                getattr(resp, "text", "")[:500] if resp is not None else "request failed"
            )
            next_backoff_s = _calc_backoff(d.retry_count) if d.status == FediDelivery.QUEUED else None
            d.next_backoff_s = next_backoff_s
            d.save(
                update_fields=[
                    "status",
                    "retry_count",
                    "last_http_status",
                    "last_error",
                    "next_backoff_s",
                ]
            )
            if act.type == "Accept":
                log_evt(
                    "accept.send.result",
                    follower_id=fol.id,
                    status=d.last_http_status,
                    ok=ok,
                    elapsed_ms=elapsed_ms,
                    error_type=None,
                    error_message=d.last_error,
                )
            log_evt(
                "delivery.failed",
                follower_id=fol.id,
                status=d.last_http_status,
                retry=d.retry_count,
                error=d.last_error,
                next_backoff_s=next_backoff_s,
            )
            if d.status == FediDelivery.QUEUED:
                raise self.retry(countdown=next_backoff_s)
            return False
    except Exception as exc:  # pragma: no cover - unexpected errors
        next_backoff_s = _calc_backoff(self.request.retries + 1)
        log_evt("delivery.exception", error=str(exc), next_backoff_s=next_backoff_s)
        if self.request.retries < MAX_RETRY:
            raise self.retry(exc=exc, countdown=next_backoff_s)
        return False


def deliver_activity_locally(activity_id, follower_id):
    """Record a delivery for a local follower without HTTP."""
    try:
        act = FediActivity.objects.get(id=activity_id)
        fol = FediFollower.objects.get(id=follower_id)
    except Exception:
        return False
    log_evt("delivery.local", follower_id=fol.id, ap_id=act.ap_id)
    return True

def backfill_posts(follower_id, limit: int = 20, max_age_days: int = 90) -> int:
    """Push the most recent activities to a newly accepted follower.

    Parameters
    ----------
    follower_id: int
        Identifier of the :class:`FediFollower`.
    limit: int, optional
        Maximum number of activities to deliver. Defaults to ``20``.
    max_age_days: int, optional
        Only activities newer than this many days are considered. ``None``
        disables the age check.

    Returns
    -------
    int
        Number of activities delivered.
    """
    try:
        fol = FediFollower.objects.select_related("actor").get(id=follower_id)
    except FediFollower.DoesNotExist:
        return 0

    if fol.state != FediFollower.ACCEPTED:
        return 0

    qs = FediActivity.objects.filter(
        actor=fol.actor,
        type="Create",
        payload__object__type="Note",
        visibility__in=["public", "followers"],
        deleted_at__isnull=True,
    ).order_by("-created_at")

    if max_age_days is not None:
        cutoff = timezone.now() - timedelta(days=max_age_days)
        qs = qs.filter(created_at__gte=cutoff)

    activities = list(qs[:limit])
    delivered = 0
    log_evt("backfill.start", follower_id=fol.id, activities=len(activities))
    for act in reversed(activities):
        local_domain = urlparse(settings.ACTIVITYPUB_DOMAIN).hostname
        if urlparse(fol.remote_actor_id).hostname == local_domain:
            deliver_activity_locally(act.id, fol.id)
        else:
            deliver_activity.delay(act.id, fol.id)
        delivered += 1
        time.sleep(0.2)
    log_evt("backfill.done", follower_id=fol.id, delivered=delivered)
    return delivered

