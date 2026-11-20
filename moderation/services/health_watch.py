"""Reading the health page on a clock, and alerting the staff when something goes wrong.

What counts as wrong is what the page marks as such: a queue that does not
answer, a task on a clock failed or overdue, most deliveries failing or some
stalled, an inbox falling behind, farewells nobody carries, migrations waiting, a
setting to fix, a deployment check, a disk running low. A problem is told the
first time it is found and not again while it lasts; once it is gone, its
alerts say so, and it is told afresh if it comes back.
"""

from __future__ import annotations

from django.db import connection, transaction
from django.urls import reverse
from django.utils import timezone

from moviebuff.logs import log_evt
from notifications.models import Notification
from notifications.services import alert_handled

from ..models import HEALTH_PROBLEM_KEY_MAX, HealthProblem
from ..selectors_health import health_report
from .alerts import alert

# Which probe each problem comes from, by the start of its key: a probe that
# cannot be read says nothing about whether its problems are gone.
PREFIX_OF = {
    "queues": "queues:",
    "beat_tasks": "beat:",
    "deliveries": "deliveries:",
    "inbox": "inbox:",
    "farewells": "farewells:",
    "pending_migrations": "migrations:",
    "configuration": "configuration:",
    "system_checks": "check:",
    "disks": "disk:",
}


def _found_in(name: str, value) -> list[str]:
    """Return the problems one reading shows, by key."""
    if name == "queues":
        return ["queues:unreachable"] if value["reason"] == "unreachable" else []
    if name == "beat_tasks":
        return [
            f"beat:failed:{task['name']}" if not task["last_ok"] else f"beat:overdue:{task['name']}"
            for task in value
            if task["last_at"] is not None and (not task["last_ok"] or task["overdue"])
        ]
    if name == "deliveries":
        return [
            key
            for key, wrong in (
                # Read with a default: a report cached before an upgrade lacks them.
                ("deliveries:failing", value.get("failing")),
                ("deliveries:stalled", value.get("stalled")),
            )
            if wrong
        ]
    if name == "inbox":
        return ["inbox:backlog"] if value["backlog"]["n"] else []
    if name == "farewells":
        return ["farewells:stranded"] if value["stranded"]["n"] else []
    if name == "pending_migrations":
        return ["migrations:pending"] if value else []
    if name == "configuration":
        return [f"configuration:{item['key']}" for item in value if item["state"] == "warn"]
    if name == "system_checks":
        return [f"check:{issue['id'] or 'unnamed'}" for issue in value]
    if name == "disks":
        return [f"disk:{disk['key']}" for disk in value if disk["low"]]
    return []


def problems_in(report: dict) -> tuple[set[str], tuple[str, ...]]:
    """Return the problems ``report`` shows, and the key prefixes it could not read."""
    found: set[str] = set()
    unread = []
    for name, prefix in PREFIX_OF.items():
        reading = report.get(name)
        if reading is None:
            # A report kept from before a probe was added says nothing of it.
            unread.append(prefix)
            continue
        if not reading.readable:
            found.add(f"unreadable:{name}")
            unread.append(prefix)
            continue
        found.update(key[:HEALTH_PROBLEM_KEY_MAX] for key in _found_in(name, reading.value))
    return found, tuple(unread)


def _alert_key(problem: HealthProblem) -> str:
    """Name one occurrence of a problem: by its row, which is new each time it comes back."""
    return f"health:{problem.key}:{problem.pk}"


def watch_health(*, now=None) -> dict:
    """Compare what the health page shows with what was told, and tell the difference.

    Returns the problems found new and those found gone.
    """
    now = now or timezone.now()
    found, unread = problems_in(health_report())
    with transaction.atomic():
        return _tell_the_difference(found, unread, now)


def _tell_the_difference(found: set[str], unread: tuple[str, ...], now) -> dict:
    # Two watches at once (one late, one run by hand) take turns: the table may
    # be empty, and an empty table has no row to lock.
    with connection.cursor() as cursor:
        cursor.execute("SELECT pg_advisory_xact_lock(hashtext('moderation.health_watch'))")
    known = {problem.key: problem for problem in HealthProblem.objects.all()}
    # A probe that could not be read keeps what it had: unread is not mended.
    found |= {key for key in known if unread and key.startswith(unread)}
    gone = sorted(known.keys() - found)
    for key in gone:
        alert_handled(_alert_key(known[key]))
    HealthProblem.objects.filter(key__in=gone).delete()
    new = sorted(found - known.keys())
    url = reverse("moderation_health")
    for key in new:
        problem = HealthProblem.objects.create(key=key, since=now)
        alert(Notification.ALERT_HEALTH, key=_alert_key(problem), url=url, detail=key)
    if new or gone:
        log_evt("health.watched", new=",".join(new), gone=",".join(gone))
    return {"new": new, "gone": gone}
