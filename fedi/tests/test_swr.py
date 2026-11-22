"""A page may mark a bounded number of remote things due, and no more."""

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

ON_THE_PAGE = PER_REQUEST_LIMIT + 5


class ScheduleRevalidationTests(TestCase):
    def setUp(self):
        cache.clear()
        # The lock and the budget bucket live in a cache shared by the whole run: a left-over
        # "fedi:swr:sweep" silences the next sweep.
        self.addCleanup(cache.clear)
        # Celery runs eagerly under test: the sweep the marking sets off would read these rows
        # inline and write a retry date on the held-back one.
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

        self.items.append(self.items[0])

        self.being_fetched = self.items[1][0]
        digest = hashlib.sha1(self.being_fetched.encode("utf-8")).hexdigest()
        cache.set("fedi:lock:" + digest, 1, 60)

        # An emptied bucket refills at capacity/window a second, so a host whose tokens ran out
        # this instant has none for a while.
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
