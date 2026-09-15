"""The rule the suite is held to, asserted like anything else.

Sibling of ``test_no_network.py``: what the runner does is said here so that
removing it fails now, rather than months later in a module that quietly stopped
exercising the branch it was written for. The failure a cache leak causes is the
kind nobody goes looking for — a guard says no, a side effect never happens, and
the assertions still pass.
"""

from django.core.cache import cache
from django.test import SimpleTestCase

KEY = "moviebuff:test:a-key-from-before"


class NoSharedCacheTests(SimpleTestCase):
    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        # Stands in for whatever ran before: the cache is the one thing a
        # rolled-back transaction does not take away with it, and setUpClass is
        # the last moment before a test of this class begins.
        cache.set(KEY, "from before")

    def test_a_test_does_not_inherit_what_was_written_before_it(self):
        self.assertIsNone(cache.get(KEY))

    def test_a_test_still_reads_back_what_it_writes_itself(self):
        cache.set(KEY, "mine")

        self.assertEqual(cache.get(KEY), "mine")
