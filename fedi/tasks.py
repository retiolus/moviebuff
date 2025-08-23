import time
from django.conf import settings

from .models import FediActivity, FediFollower, FediDelivery
from .utils import post_activity, fetch_actor, HttpSignatureError
from .utils_actor import canonicalize_local_actor
from moviebuff.logs import log_evt


MAX_RETRY = getattr(settings, "FEDI_MAX_RETRY", 5)
BACKOFF_BASE = getattr(settings, "FEDI_BACKOFF_BASE", 2)


def _choose_target(f: FediFollower) -> str:
    return f.inbox or f.shared_inbox or ""


def deliver_activity(activity_id, follower_id):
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
        resp = post_activity(act.actor, target, act.payload)
        ok = bool(resp and 200 <= resp.status_code < 300)
        d.last_http_status = getattr(resp, "status_code", None)
        if ok:
            d.status = FediDelivery.SENT
            d.last_error = ""
            fol.last_http_status = d.last_http_status
            fol.save(update_fields=["last_http_status"])
            d.save(update_fields=["status", "last_http_status", "last_error"])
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
            d.save(
                update_fields=["status", "retry_count", "last_http_status", "last_error"]
            )
            log_evt(
                "delivery.failed",
                follower_id=fol.id,
                status=d.last_http_status,
                retry=d.retry_count,
                error=d.last_error,
            )
            if d.status == FediDelivery.QUEUED and not getattr(
                settings, "FEDI_DELIVERY_ASYNC", False
            ):
                time.sleep(BACKOFF_BASE ** d.retry_count)
                return deliver_activity(activity_id, follower_id)
            return False
    except Exception as exc:  # pragma: no cover - unexpected errors
        log_evt("delivery.exception", error=str(exc))
        return False

