"""A host's budget reads the clock, and a clock that restarted owes it nothing."""

from unittest.mock import patch

from django.core.cache import cache
from django.test import SimpleTestCase

from fedi.services.host_budget import HostBudget

HOST = "peer.example"
BEFORE_THE_REBOOT = 31_536_000.0
AFTER_THE_REBOOT = 60.0


def at(moment: float):
    return patch("fedi.services.host_budget.time.monotonic", return_value=moment)


class HostBudgetClockTests(SimpleTestCase):
    def setUp(self):
        cache.clear()
        self.budget = HostBudget(50, 300)

    def spend_one_before_the_reboot(self):
        with at(BEFORE_THE_REBOOT):
            self.budget.consume(HOST)

    def test_a_clock_gone_backwards_finds_the_bucket_full(self):
        self.spend_one_before_the_reboot()

        with at(AFTER_THE_REBOOT):
            self.assertTrue(self.budget.has_room(HOST))
            self.assertEqual(self.budget.consume(HOST), (True, 0.0, 49))

    def test_the_bucket_counts_on_from_the_new_clock(self):
        self.spend_one_before_the_reboot()
        with at(AFTER_THE_REBOOT):
            self.budget.consume(HOST)

        with at(AFTER_THE_REBOOT):
            self.assertEqual(self.budget.consume(HOST), (True, 0.0, 48))

    def test_a_bucket_left_owing_never_asks_past_the_time_it_takes_to_fill_one_token(self):
        cache.set(f"fedi:hb:{HOST}", (-5_255_941.0, AFTER_THE_REBOOT), timeout=300)

        with at(AFTER_THE_REBOOT):
            self.assertFalse(self.budget.has_room(HOST))
            allowed, wait, _left = self.budget.consume(HOST)

        self.assertFalse(allowed)
        self.assertEqual(wait, 6.0)

    def test_a_clock_going_forward_still_refills_at_the_rate(self):
        drained = HostBudget(1, 60)
        with at(100.0):
            self.assertTrue(drained.consume(HOST)[0])
            self.assertFalse(drained.consume(HOST)[0])
        with at(100.0 + 60):
            self.assertTrue(drained.consume(HOST)[0])
