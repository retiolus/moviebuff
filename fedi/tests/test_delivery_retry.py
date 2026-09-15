"""A delivery that failed waits, and no two of them wait exactly the same time.

Every retry in :mod:`fedi.tasks` takes its countdown from ``_calc_backoff``,
which raises ``BACKOFF_BASE`` to the attempt and multiplies the result by a
random factor before capping it. The factor is what is pinned here: fixed, the
countdown becomes a number a test can name, and the multiplication is shown to
happen at all. Without it a peer that went down mid-fanout is handed every
queued delivery back at the same instant, over and over.
"""

from unittest.mock import patch

from django.test import SimpleTestCase

from fedi.tasks import BACKOFF_BASE, MAX_BACKOFF_S, _calc_backoff


class DeliveryBackoffTests(SimpleTestCase):
    def test_calc_backoff_jitter(self):
        # ``fedi.tasks.random`` is the stdlib module itself, so the patch stands
        # for the whole process while it is open: it covers the one call, and the
        # jitter every other caller draws is left alone.
        with patch("fedi.tasks.random.uniform", return_value=1.1):
            countdown = _calc_backoff(3)

        # The wait is capped at MAX_BACKOFF_S (fedi/tasks.py:96), so the cap
        # belongs in the expectation — though at this depth the default base of
        # three asks for 30 s, nowhere near the half-hour ceiling.
        self.assertEqual(countdown, min(MAX_BACKOFF_S, int(round((BACKOFF_BASE**3) * 1.1))))
