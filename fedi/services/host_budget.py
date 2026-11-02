"""How many requests this server may make of one host in a window, shared by every reader.

A token bucket per host, kept in the cache so that every worker draws on the same
one: the refresher and the revalidation sweep both
ask the same server, and a budget each would multiply what it is asked.
"""

from __future__ import annotations

import time

from django.conf import settings
from django.core.cache import cache


class HostBudget:
    """A token bucket per host; ``capacity`` and ``window`` default to the settings."""

    def __init__(self, capacity: int | None = None, window: int | None = None):
        self._capacity = capacity
        self._window = window

    @property
    def capacity(self) -> int:
        if self._capacity is not None:
            return self._capacity
        return getattr(settings, "FEDI_HOST_BUDGET_TOKENS", 50)

    @property
    def window(self) -> int:
        if self._window is not None:
            return self._window
        return getattr(settings, "FEDI_HOST_BUDGET_WINDOW", 300)

    @property
    def rate(self) -> float:
        return self.capacity / self.window if self.window else self.capacity

    def _left(self, key: str, now: float) -> float:
        tokens, last = cache.get(key, (self.capacity, now))
        elapsed = now - last
        if elapsed < 0:
            # The monotonic clock starts again at boot and the file cache keeps its
            # keys across one: read as time owed, a whole uptime puts a host off by
            # as long, and a read refused then writes the far date on its row.
            return self.capacity
        return max(0.0, min(self.capacity, tokens + elapsed * self.rate))

    def has_room(self, host: str) -> bool:
        """Whether ``host`` could be asked now, without spending anything."""
        return self._left(f"fedi:hb:{host}", time.monotonic()) >= 1

    def consume(self, host: str) -> tuple[bool, float, float]:
        """Spend one request on ``host``: ``(allowed, seconds to wait, tokens left)``."""
        key = f"fedi:hb:{host}"
        now = time.monotonic()
        tokens = self._left(key, now)
        if tokens >= 1:
            tokens -= 1
            cache.set(key, (tokens, now), timeout=self.window or None)
            return True, 0.0, tokens
        rate = self.rate
        wait = (1 - tokens) / rate if rate else self.window
        cache.set(key, (tokens, now), timeout=self.window or None)
        return False, wait, tokens


HOST_BUDGET = HostBudget()
