"""A budget is spent within a window, and the next window starts it afresh."""

from unittest.mock import patch

from django.core.cache import cache
from django.test import SimpleTestCase

from moviebuff.throttle import within_budget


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
