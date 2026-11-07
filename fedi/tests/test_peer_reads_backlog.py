"""What an honest peer's list waits behind, with reads from peers on one process of their own."""

from collections import deque
from datetime import timedelta
from unittest.mock import patch

from celery import current_app
from django.core.cache import cache
from django.test import TestCase, override_settings
from django.utils import timezone

from fedi.models import FediRemoteActor, FediRemoteList
from fedi.services import remote_list_reading as reading
from fedi.services.remote_list_reading import (
    PUBLIC_AUDIENCE,
    _Walk,
    claim_due,
    claimed_until,
    read_remote_list,
)

# What the deployment notes take a hostile read to last: a walk stopped at its deadline
# by a page answering inside its own time limit.
SECONDS_A_HOSTILE_READ = 160
SECONDS_BETWEEN_BEATS = 60
QUEUE = "peer-reads"


def queue_of(task: str) -> str:
    return current_app.amqp.router.route({}, task, (), {})["queue"].name


def a_list(host: str, n: int, *, now) -> FediRemoteList:
    actor, _ = FediRemoteActor.objects.get_or_create(
        id=f"https://{host}/users/a",
        defaults={"username": "a", "host": host, "is_moviebuff": True, "server": host},
    )
    return FediRemoteList.objects.create(
        remote_actor=actor,
        note_id=f"https://{host}/notes/{n}",
        list_id=f"https://{host}/lists/{n}",
        href=f"https://{host}/lists/{n}",
        name=f"list {n}",
        audience=PUBLIC_AUDIENCE,
        items_url=f"https://{host}/lists/{n}/items",
        published=now,
        updated=now,
        read_after=now,
    )


def minutes_until_read(*, sites: int, lists_each: int, arrives_after_s: int, give_up_s: int):
    """Run one process on a clock of its own, and return how long the honest list waited.

    The sweep goes where the real router sends it. Beside the queue of reads it runs
    as soon as beat sends it, as on a worker with nothing to do; in that queue it
    takes its place behind them.
    """
    sweep_waits = queue_of("fedi.tasks.read_peer_lists") == queue_of(
        "fedi.tasks.read_remote_list_task"
    )
    start = timezone.now()
    for site in range(sites):
        for n in range(lists_each):
            a_list(f"s{site}.example", n, now=start - timedelta(minutes=5))
    honest = None
    clock, next_beat = 0, 0
    fifo = deque()

    def sweep():
        now = start + timedelta(seconds=clock)
        fifo.extend(("read", pk, claimed_until(now)) for pk in claim_due(now=now))

    def walk(row, *, member, items_url="", deadline):
        return _Walk([], 1, failed=row.pk != getattr(honest, "pk", None))

    with patch.object(reading, "_walk", side_effect=walk):
        while clock < give_up_s:
            if honest is None and clock >= arrives_after_s:
                honest = a_list("honest.example", 1, now=start + timedelta(seconds=clock))
            while next_beat <= clock:
                next_beat += SECONDS_BETWEEN_BEATS
                if sweep_waits:
                    fifo.append(("sweep",))
                else:
                    sweep()
            if not fifo:
                clock = next_beat
                continue
            job = fifo.popleft()
            if job[0] == "sweep":
                sweep()
                continue
            _kind, pk, claim = job
            result = read_remote_list(pk, now=start + timedelta(seconds=clock), claim=claim)
            if result.outcome == "claimed_again":
                continue
            if honest is not None and pk == honest.pk:
                return (clock - arrives_after_s) / 60
            clock += SECONDS_A_HOSTILE_READ
    return None


@override_settings(ACTIVITYPUB_ENABLED=True, CELERY_PEER_READS_QUEUE=QUEUE)
class HonestListBehindHostileOnesTests(TestCase):
    def setUp(self):
        cache.clear()

    def test_a_list_arriving_late_is_read_behind_sites_with_many_lists(self):
        waited = minutes_until_read(
            sites=8, lists_each=30, arrives_after_s=2 * 3600, give_up_s=6 * 3600
        )

        self.assertIsNotNone(waited, "still unread after 4 hours")
        self.assertLess(waited, 60)

    def test_lapsed_claims_do_not_multiply_the_reads_waiting(self):
        reads = []
        real = read_remote_list

        def counted(pk, *, now, claim=None):
            result = real(pk, now=now, claim=claim)
            reads.append(result.outcome)
            return result

        with patch(f"{__name__}.read_remote_list", side_effect=counted):
            minutes_until_read(sites=8, lists_each=30, arrives_after_s=3600, give_up_s=3 * 3600)

        self.assertNotIn("claimed_again", reads)
