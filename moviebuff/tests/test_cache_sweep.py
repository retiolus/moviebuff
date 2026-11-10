"""The hourly sweep of the file cache, which otherwise keeps expired counters on disk."""

import tempfile
import time
from unittest.mock import patch

from django.core.cache import caches
from django.test import SimpleTestCase, override_settings

from moviebuff.tasks import forget_expired_cache_entries
from moviebuff.throttle import within_budget


class CacheSweepTests(SimpleTestCase):
    def setUp(self):
        self.folder = tempfile.TemporaryDirectory()
        self.addCleanup(self.folder.cleanup)

    def test_a_counter_past_its_window_is_deleted_from_disk(self):
        settings = {
            "default": {
                "BACKEND": "django.core.cache.backends.filebased.FileBasedCache",
                "LOCATION": self.folder.name,
            }
        }
        with override_settings(CACHES=settings):
            backend = caches["default"]
            within_budget("test:sweep", "203.0.113.7", 5, window=60)
            backend.set("still:good", 1, 24 * 3600)
            self.assertEqual(len(backend._list_cache_files()), 2)

            later = time.time() + 2 * 3600
            with patch("django.core.cache.backends.filebased.time.time", return_value=later):
                removed = forget_expired_cache_entries()
            remaining = len(backend._list_cache_files())

        self.assertEqual(removed, 1)
        self.assertEqual(remaining, 1)

    def test_another_backend_is_left_to_expire_its_own(self):
        self.assertEqual(forget_expired_cache_entries(), 0)
