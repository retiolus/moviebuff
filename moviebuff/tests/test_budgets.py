"""A budget is spent within a window: a fixed one that turns, or the hour before now."""

from unittest.mock import patch

from django.core.cache import cache
from django.test import SimpleTestCase

from moviebuff.throttle import within_budget, within_rolling_budget


class BudgetTests(SimpleTestCase):
    def setUp(self):
        cache.clear()

    def spend(self, at, budget=2):
        with patch("moviebuff.throttle.time.time", return_value=at):
            return within_budget("test", "203.0.113.7", budget)

    def test_a_burst_past_the_budget_is_refused_until_the_window_turns(self):
        self.assertEqual([self.spend(10.0) for _ in range(3)], [True, True, False])
        self.assertTrue(self.spend(70.0))

    def test_a_caller_who_keeps_calling_inside_the_budget_is_never_refused(self):
        # Every forty seconds: never more than two in any one minute, and never
        # a whole minute of silence either.
        self.assertTrue(all(self.spend(5 + call * 40.0) for call in range(50)))


class RollingBudgetTests(SimpleTestCase):
    def setUp(self):
        cache.clear()

    def spend(self, at, budget=2):
        with patch("moviebuff.throttle.time.time", return_value=at):
            return within_rolling_budget("test", "203.0.113.7", budget, window=3600)

    def test_the_edge_of_the_hour_lets_no_second_budget_through(self):
        # Two just before the hour turns, then two just after: a fixed window
        # would hand a fresh budget at 3600.
        self.assertEqual(
            [self.spend(3590.0), self.spend(3595.0), self.spend(3605.0), self.spend(3610.0)],
            [True, True, False, False],
        )

    def test_a_spend_an_hour_old_is_forgotten(self):
        self.spend(100.0)
        self.spend(200.0)

        self.assertFalse(self.spend(3699.0))
        self.assertTrue(self.spend(3701.0))

    def test_a_caller_with_no_address_is_let_through(self):
        with patch("moviebuff.throttle.time.time", return_value=1.0):
            self.assertTrue(all(within_rolling_budget("test", "", 0, window=60) for _ in range(3)))
