"""What the health page reads: queues, tasks on a clock, backlogs, settings, disk, versions.

Every reading is taken on its own, so one that fails shows as unreadable on its
line and leaves the rest standing. The whole report is kept for a minute: it
holds nothing about whoever asks.
"""

import logging
import os
import platform
import shutil
from dataclasses import dataclass
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

import celery
import django
import redis
from celery.schedules import crontab, maybe_schedule
from django.conf import settings
from django.core.cache import cache
from django.core.checks import WARNING, run_checks
from django.core.checks.messages import CheckMessage
from django.db import connection, transaction
from django.db.migrations.executor import MigrationExecutor
from django.db.models import Count, Max, Q
from django.utils import timezone

from fedi.models import FediDelivery, FediFarewell, FediInboxActivity, FediRemoteState, FediServer
from fedi.services.farewell import stranded
from moviebuff.task_runs import last_run
from moviebuff.version import running_version

logger = logging.getLogger(__name__)

CACHE_KEY = "health:report"
CACHE_SECONDS = 60

# How many rows a count looks at before saying "more": a backlog past this is
# already the answer, and counting it exactly would read a table whose
# ``status`` has no index.
COUNT_CAP = 10_000
# Deliveries are read from the newest of this many ids: the table is indexed on
# neither its status nor its age, and what is wrong with deliveries is recent.
DELIVERY_WINDOW = 50_000

STUCK_DELIVERY_AFTER = timedelta(hours=1)
# A delivery's ``updated_at`` is when it was last sent out (a post, or its
# edit): trying again and ending leave it be. Retries back off over about
# eighty minutes, so of those sent out in the last three hours the ones still
# trying are left aside and the rest have ended. Deliveries are said to be
# failing when most of those failed, and enough did for that to mean something:
# one server gone away fails every delivery to it, and that is its trouble.
FAILING_OVER = timedelta(hours=3)
FAILING_AT_LEAST = 10
# Past every retry it could make, one still queued is one nothing works on.
STALLED_DELIVERY_AFTER = timedelta(hours=2)
INBOX_BACKLOG_AFTER = timedelta(minutes=5)
# Slack on top of a task's rhythm before it is called overdue, which absorbs a run
# that began late or took a while.
OVERDUE_GRACE = timedelta(minutes=5)
# Mirrors ``fedi.services.refresher.refresh_remote_batch``, which picks what is due.
REMOTE_STATE_HARD_TTL = timedelta(days=30)

LOW_DISK_BYTES = 1024**3
LOW_DISK_SHARE = 0.10
PAUSED_SERVERS_SHOWN = 20


@dataclass(frozen=True)
class Reading:
    """One probe's result: its value, or the fact that it could not be read."""

    value: Any = None
    readable: bool = True


def _read(probe) -> Reading:
    try:
        # A savepoint each: a query that fails must not abort the transaction
        # the next probe, or the health watch, goes on in.
        with transaction.atomic():
            return Reading(probe())
    except Exception:  # noqa: BLE001 - boundary: one failing probe must not take the page down
        logger.exception("Health probe %s failed", probe.__name__)
        return Reading(readable=False)


def _capped(queryset) -> dict:
    """Count ``queryset`` up to :data:`COUNT_CAP`, saying whether there is more."""
    found = queryset.order_by().values("pk")[: COUNT_CAP + 1].count()
    return {"n": min(found, COUNT_CAP), "more": found > COUNT_CAP}


def _broker_client(url: str) -> redis.Redis:
    return redis.Redis.from_url(url, socket_timeout=1, socket_connect_timeout=1)


def queues() -> dict:
    """Return how many messages wait on each queue this server's workers read.

    ``reason`` says why a length is ``None``: the broker is not Redis, which is the
    only one whose queues can be counted from here, or it did not answer.
    """
    names = [getattr(settings, "CELERY_TASK_DEFAULT_QUEUE", "celery")]
    if settings.CELERY_PEER_READS_QUEUE:
        names.append(settings.CELERY_PEER_READS_QUEUE)
    unknown = {"reason": "", "queues": [{"name": name, "length": None} for name in names]}
    url = settings.CELERY_BROKER_URL
    if urlsplit(url).scheme not in ("redis", "rediss"):
        return {**unknown, "reason": "not_redis"}
    client = None
    try:
        client = _broker_client(url)
        lengths = [client.llen(name) for name in names]
    except (redis.RedisError, OSError):
        logger.warning("The broker did not answer for the queue lengths", exc_info=True)
        return {**unknown, "reason": "unreachable"}
    finally:
        if client is not None:
            client.close()
    return {
        "reason": "",
        "queues": [{"name": name, "length": n} for name, n in zip(names, lengths, strict=True)],
    }


def _next_fire(schedule: crontab, after: datetime) -> datetime:
    """Return the first run of a crontab after ``after``, on a clock held at that instant.

    Celery reads its own clock inside ``remaining_estimate``; a copy pinned to
    ``after`` keeps that read from landing a few microseconds past the instant asked about.
    """
    pinned = type(schedule)(*schedule.__reduce__()[1], nowfun=lambda: after, app=schedule.app)
    return after + pinned.remaining_estimate(after)


def _interval_of(schedule) -> timedelta | None:
    """Return the gap between two runs, which a crontab only gives as the next two."""
    if isinstance(schedule, crontab):
        first = _next_fire(schedule, timezone.now().astimezone(schedule.tz))
        following = _next_fire(schedule, first)
        return timedelta(seconds=round((following - first).total_seconds()))
    return schedule.run_every


def beat_tasks() -> list[dict]:
    """Return each task on the beat schedule with its last run and whether it is overdue."""
    rows = []
    for name, entry in sorted(settings.CELERY_BEAT_SCHEDULE.items()):
        schedule = maybe_schedule(entry["schedule"])
        recorded = last_run(entry["task"])
        try:
            interval = _interval_of(schedule)
        except (AttributeError, TypeError, ValueError):
            logger.warning("No rhythm worked out for %s", name, exc_info=True)
            interval = None
        overdue = False
        if recorded is not None:
            # A crontab names its hours in the timezone beat runs in; the run was
            # recorded in UTC, and Celery reads the hour off whatever it is handed.
            due_in = schedule.remaining_estimate(recorded[0].astimezone(schedule.tz))
            overdue = due_in + OVERDUE_GRACE < timedelta(0)
        rows.append(
            {
                "name": name,
                "task": entry["task"],
                "interval": interval,
                "last_at": recorded[0] if recorded else None,
                "last_ok": recorded[1] if recorded else None,
                "overdue": overdue,
            }
        )
    return rows


def deliveries() -> dict:
    """Return the failed deliveries and the ones stuck in the queue, among the newest.

    ``failing`` says whether most of those sent out lately that ended failed,
    ``stalled`` whether any is still queued past every retry it could make.
    """
    newest = FediDelivery.objects.aggregate(top=Max("pk"))["top"] or 0
    recent = FediDelivery.objects.filter(pk__gt=newest - DELIVERY_WINDOW)
    now = timezone.now()
    lately = recent.filter(
        updated_at__gte=now - FAILING_OVER,
        status__in=[FediDelivery.SENT, FediDelivery.FAILED],
    ).aggregate(ended=Count("pk"), failed=Count("pk", filter=Q(status=FediDelivery.FAILED)))
    return {
        "failed": _capped(recent.filter(status=FediDelivery.FAILED)),
        "stuck": _capped(
            recent.filter(status=FediDelivery.QUEUED, created_at__lt=now - STUCK_DELIVERY_AFTER)
        ),
        "stalled": recent.filter(
            status=FediDelivery.QUEUED, updated_at__lt=now - STALLED_DELIVERY_AFTER
        ).exists(),
        "failing": lately["ended"] >= FAILING_AT_LEAST and lately["failed"] * 2 > lately["ended"],
        "window": DELIVERY_WINDOW,
    }


def paused_servers() -> dict:
    paused = FediServer.objects.exclude(delivery_paused_at=None)
    shown = paused.order_by("-delivery_paused_at").values_list(
        "host", "delivery_paused_at", "paused_by_hand"
    )[:PAUSED_SERVERS_SHOWN]
    return {
        "count": paused.count(),
        "servers": [
            {"host": host, "since": since, "by_hand": by_hand} for host, since, by_hand in shown
        ],
    }


def inbox() -> dict:
    """Return what the inbox has not got to, and the mentions kept for the moderators."""
    late_before = timezone.now() - INBOX_BACKLOG_AFTER
    return {
        "backlog": _capped(
            FediInboxActivity.objects.filter(
                status=FediInboxActivity.RECEIVED, created_at__lt=late_before
            )
        ),
        "held": _capped(FediInboxActivity.objects.filter(status=FediInboxActivity.HELD)),
    }


def farewells() -> dict:
    return {
        "pending": _capped(FediFarewell.objects.filter(sent_at__isnull=True)),
        "stranded": _capped(stranded()),
    }


def remote_states_due() -> dict:
    now = timezone.now()
    due = (
        Q(next_retry_at__lte=now)
        | Q(last_checked_at__isnull=True, next_retry_at__isnull=True)
        | Q(last_checked_at__lte=now - REMOTE_STATE_HARD_TTL)
    )
    return _capped(FediRemoteState.objects.filter(due))


def pending_migrations() -> list[str]:
    executor = MigrationExecutor(connection)
    plan = executor.migration_plan(executor.loader.graph.leaf_nodes())
    return [
        f"{migration.app_label}.{migration.name}" for migration, backwards in plan if not backwards
    ]


def _cache_dir() -> Path | None:
    cache_settings = settings.CACHES["default"]
    if not cache_settings["BACKEND"].endswith("FileBasedCache"):
        return None
    return Path(cache_settings["LOCATION"])


def _directory_problem(path: Path) -> str:
    """Say what is wrong with a directory written to: ``missing``, ``read_only`` or nothing."""
    if not path.is_dir():
        return "missing"
    return "" if os.access(path, os.W_OK | os.X_OK) else "read_only"


def configuration() -> list[dict]:
    """Return what the server needs set, each as ``ok``, ``warn`` or ``na``.

    A directory carries its ``path`` and, when it is not usable, its ``problem``.
    """
    production = settings.DJANGO_ENV == "production"
    items = [
        {"key": "email", "state": "ok" if settings.EMAIL_HOST else "warn"},
        {"key": "web_push", "state": "ok" if settings.WEBPUSH_ENABLED else "warn"},
        {
            "key": "trusted_proxies",
            "state": "ok" if settings.TRUSTED_PROXIES else ("warn" if production else "na"),
        },
        {"key": "signed_fetch", "state": "ok" if settings.FEDI_SIGNED_FETCH_ENABLED else "warn"},
        {"key": "activitypub", "state": "ok" if settings.ACTIVITYPUB_ENABLED else "warn"},
    ]
    for key, path in (("export_dir", settings.EXPORT_DIR), ("cache_dir", _cache_dir())):
        if path is None:
            items.append({"key": key, "state": "na"})
            continue
        problem = _directory_problem(path)
        items.append(
            {
                "key": key,
                "state": "warn" if problem else "ok",
                "path": str(path),
                "problem": problem,
            }
        )
    return items


def system_checks() -> list[dict]:
    """Return the warnings and errors of Django's deployment checks, by id and message."""
    silenced = set(settings.SILENCED_SYSTEM_CHECKS)
    found = [
        issue
        for issue in run_checks(include_deployment_checks=True)
        if issue.level >= WARNING and issue.id not in silenced
    ]
    return [
        {"id": issue.id, "message": issue.msg, "error": issue.level > WARNING}
        for issue in _in_order(found)
    ]


def _in_order(issues: list[CheckMessage]) -> list[CheckMessage]:
    return sorted(issues, key=lambda issue: (-issue.level, issue.id or ""))


def disks() -> list[dict]:
    """Return the free space of the filesystems the exports and the cache are written to."""
    rows = []
    for key, path in (("export_dir", settings.EXPORT_DIR), ("cache_dir", _cache_dir())):
        if path is None:
            continue
        existing = Path(path)
        while not existing.exists() and existing != existing.parent:
            existing = existing.parent
        usage = shutil.disk_usage(existing)
        rows.append(
            {
                "key": key,
                "path": str(path),
                "free": usage.free,
                "total": usage.total,
                "low": usage.free < LOW_DISK_BYTES or usage.free < usage.total * LOW_DISK_SHARE,
            }
        )
    return rows


def database_size() -> int:
    with connection.cursor() as cursor:
        cursor.execute("SELECT pg_database_size(current_database())")
        return cursor.fetchone()[0]


def versions() -> dict:
    with connection.cursor() as cursor:
        cursor.execute("SHOW server_version")
        database = cursor.fetchone()[0]
    return {
        "moviebuff": running_version(),
        "django": django.get_version(),
        "python": platform.python_version(),
        "postgresql": database,
        "celery": celery.__version__,
    }


PROBES = (
    queues,
    beat_tasks,
    deliveries,
    paused_servers,
    inbox,
    farewells,
    remote_states_due,
    pending_migrations,
    configuration,
    system_checks,
    disks,
    database_size,
    versions,
)


def health_report() -> dict[str, Reading]:
    """Return every reading by probe name, from the cache while it is under a minute old."""
    try:
        report = cache.get(CACHE_KEY)
    except Exception:  # noqa: BLE001 - boundary: a cache that cannot be read is no reason to refuse the page
        logger.exception("Could not read the cached health report")
        report = None
    if report is not None:
        return report
    report = {probe.__name__: _read(probe) for probe in PROBES}
    try:
        cache.set(CACHE_KEY, report, CACHE_SECONDS)
    except Exception:  # noqa: BLE001 - same boundary
        logger.exception("Could not cache the health report")
    return report
