"""A page may mark a bounded number of remote things due, and no more.

Everyone who opens a note walks the answers hanging off it, and every answer is
something another server holds. Marking them all due would turn one reader into
a queue of fetches against a dozen strangers, so four things hold the marking
back: a ceiling per request, one entry per IRI however often the page draws it,
a lock saying somebody is already asking, and whatever is left of the budget for
that host. Each of those is a decision, and each is written down — a fetch this
page dropped is visible nowhere else.
"""

import hashlib
import time
from datetime import timedelta
from unittest.mock import patch

from django.core.cache import cache
from django.test import TestCase
from django.utils import timezone

from fedi import swr, tasks
from fedi.models import FediRemoteState
from fedi.swr import PER_REQUEST_LIMIT

# More remote things on one page than one page may mark, with room to spare for
# the two that are held back on purpose below.
ON_THE_PAGE = PER_REQUEST_LIMIT + 5


class ScheduleRevalidationTests(TestCase):
    def setUp(self):
        cache.clear()
        # The lock and the budget bucket live in a cache one process shares for
        # the whole run, so what is seeded here must not outlive the test
        # either: a "fedi:swr:sweep" left behind silences the next sweep, and
        # the next test reads that as an answer nobody asked about.
        self.addCleanup(cache.clear)
        # Celery runs eagerly under test, so the sweep the marking sets off
        # would read these rows back inline and write a retry date on the one
        # held back for its budget. What is on trial here is the marking; the
        # reading has its own module.
        self.enterContext(patch.object(tasks, "_queue"))

        now = timezone.now()
        self.items = []
        for i in range(ON_THE_PAGE):
            iri = f"https://h{i}.ex/obj{i}"
            FediRemoteState.objects.create(
                ap_id=iri,
                kind=FediRemoteState.REPLY,
                host=f"h{i}.ex",
                last_success_at=now - timedelta(days=2),
                stale_ttl_seconds=1,
            )
            self.items.append((iri, FediRemoteState.REPLY))

        # The same answer, drawn twice by the one page.
        self.items.append(self.items[0])

        self.being_fetched = self.items[1][0]
        digest = hashlib.sha1(self.being_fetched.encode("utf-8")).hexdigest()
        cache.set("fedi:lock:" + digest, 1, 60)

        # An emptied bucket refills at capacity/window a second (fedi/swr.py:34),
        # so a host whose tokens ran out this instant has none for a while yet.
        self.out_of_budget = self.items[2][0]
        cache.set("fedi:hb:h2.ex", (0, time.monotonic()), timeout=60)

    def test_only_the_per_request_limit_is_ever_scheduled(self):
        swr.schedule_revalidation(self.items)

        marked = FediRemoteState.objects.filter(next_retry_at__isnull=False)
        self.assertEqual(marked.count(), PER_REQUEST_LIMIT)

    def test_something_already_being_fetched_is_not_scheduled_again(self):
        swr.schedule_revalidation(self.items)

        held = FediRemoteState.objects.get(ap_id=self.being_fetched)
        self.assertIsNone(held.next_retry_at)

    def test_a_host_with_nothing_left_in_its_budget_is_left_alone(self):
        swr.schedule_revalidation(self.items)

        held = FediRemoteState.objects.get(ap_id=self.out_of_budget)
        self.assertIsNone(held.next_retry_at)

    def test_every_decision_is_written_down(self):
        with patch.object(swr, "log_evt") as log:
            swr.schedule_revalidation(self.items)

        # ``None`` is the one that went through; the three others are why the
        # rest of what this page drew was never asked about.
        dropped = {
            call.kwargs.get("dropped")
            for call in log.call_args_list
            if call.args[0] == "swr.schedule"
        }
        self.assertEqual(dropped, {None, "limit", "lock", "budget"})
