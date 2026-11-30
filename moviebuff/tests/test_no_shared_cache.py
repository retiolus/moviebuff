"""The suite's cache isolation, asserted like anything else.

A cache leak is invisible: a guard says no, a side effect never happens, the assertions still pass.
"""

from django.core.cache import cache
from django.test import SimpleTestCase

KEY = "moviebuff:test:a-key-from-before"


class NoSharedCacheTests(SimpleTestCase):
    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        # A rolled-back transaction does not clear the cache; setUpClass is the last moment before
        # the class runs.
        cache.set(KEY, "from before")

    def test_a_test_does_not_inherit_what_was_written_before_it(self):
        self.assertIsNone(cache.get(KEY))

    def test_a_test_still_reads_back_what_it_writes_itself(self):
        cache.set(KEY, "mine")

        self.assertEqual(cache.get(KEY), "mine")
