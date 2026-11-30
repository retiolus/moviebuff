"""When each beat task last finished, cached for the health page (a cleared cache forgets)."""

import logging
from datetime import datetime

from celery import states
from django.conf import settings
from django.core.cache import cache
from django.utils import timezone

logger = logging.getLogger(__name__)

KEY = "health:task:%s"


def beat_task_names() -> set[str]:
    return {entry["task"] for entry in settings.CELERY_BEAT_SCHEDULE.values()}


def record_run(task_name: str, *, ok: bool) -> None:
    """Remember that a task on the beat schedule has just finished, and how; never raises."""
    if task_name not in beat_task_names():
        return
    try:
        cache.set(KEY % task_name, {"at": timezone.now().isoformat(), "ok": ok}, timeout=None)
    except Exception:  # noqa: BLE001 - boundary: a signal handler must not break a task
        logger.exception("Could not record the run of %s", task_name)


def last_run(task_name: str) -> tuple[datetime, bool] | None:
    recorded = cache.get(KEY % task_name)
    if not isinstance(recorded, dict):
        return None
    try:
        return datetime.fromisoformat(recorded["at"]), bool(recorded["ok"])
    except (KeyError, TypeError, ValueError):
        return None


def on_task_postrun(sender=None, state=None, **_):
    record_run(getattr(sender, "name", ""), ok=state == states.SUCCESS)


def on_task_failure(sender=None, **_):
    record_run(getattr(sender, "name", ""), ok=False)
