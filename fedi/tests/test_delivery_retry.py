"""A delivery that failed waits, and no two of them wait exactly the same time."""

from unittest.mock import patch

from django.test import SimpleTestCase

from fedi.tasks import BACKOFF_BASE, MAX_BACKOFF_S, _calc_backoff


class DeliveryBackoffTests(SimpleTestCase):
    def test_calc_backoff_jitter(self):
        # ``fedi.tasks.random`` is the stdlib module itself: the patch covers every caller while
        # it is open.
        with patch("fedi.tasks.random.uniform", return_value=1.1):
            countdown = _calc_backoff(3)

        self.assertEqual(countdown, min(MAX_BACKOFF_S, int(round((BACKOFF_BASE**3) * 1.1))))
