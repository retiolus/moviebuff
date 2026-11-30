"""How many requests this server may make of one site in a window, shared by every reader.

A site, not a host (a subdomain is free to mint); named addresses use :data:`NAMED_BUDGET`.
"""

from __future__ import annotations

import ipaddress
import time
from urllib.parse import urlparse

from django.conf import settings
from django.core.cache import cache

from fedi.models import host_name

# An address that could not answer is left alone, or a page of notes naming it retries per
# note; up to the slowest retry of a held entry.
HOLD_SECONDS = 2 * 60
HOLD_ASKED_MAX = 30 * 60

# How much of a site another site's words may ask for: no more than a few a minute, however
# many senders there are, since a name to send from costs nothing to mint.
NAMED_TOKENS = 10
NAMED_WINDOW = 5 * 60

# Every second an answer holds a worker past this costs a request more: a server answering just
# inside its time limit would otherwise spend its refill for ever.
ANSWER_FREE_SECONDS = 1


# Second levels a country's registry sells names under, as in ``example.co.uk``.
_SOLD_UNDER = frozenset({"ac", "co", "com", "edu", "gov", "ne", "net", "or", "org"})


def site_of(host: str) -> str:
    """Return the name ``host`` is registered under, or near enough to it.

    Without a public-suffix list this errs towards grouping servers.
    """
    host = host_name(host)
    try:
        ipaddress.ip_address(host.strip("[]"))
        return host
    except ValueError:
        pass
    labels = host.split(".")
    sold_under = len(labels) > 2 and len(labels[-1]) == 2 and labels[-2] in _SOLD_UNDER
    return ".".join(labels[-3:] if sold_under else labels[-2:])


def authority_of(url: str) -> str:
    """Return the host and port a request to ``url`` dials, or ``""`` when it names none.

    What a hold is on: a dead name below a site says nothing about the rest of it.
    """
    try:
        parsed = urlparse(url)
        host, port = parsed.hostname, parsed.port
    except ValueError:
        return ""
    return f"{host_name(host)}:{443 if port is None else port}" if host else ""


def site_at(url: str) -> str:
    """Return the site of the host an address names, or ``""`` when it names none."""
    try:
        host = urlparse(url).hostname if isinstance(url, str) else ""
    except ValueError:
        return ""
    return site_of(host) if host else ""


class HostBudget:
    """A token bucket per site; ``capacity`` and ``window`` default to the settings.

    ``namespace`` separates budgets' keys; an address on hold in ``beside`` is on hold here too.
    """

    def __init__(
        self,
        capacity: int | None = None,
        window: int | None = None,
        *,
        namespace: str = "fedi:hb",
        beside: HostBudget | None = None,
    ):
        self._capacity = capacity
        self._window = window
        self._namespace = namespace
        self._beside = beside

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

    def _key(self, host: str) -> str:
        return f"{self._namespace}:{site_of(host)}"

    def _left(self, key: str, now: float) -> float:
        tokens, last = cache.get(key, (self.capacity, now))
        elapsed = now - last
        if elapsed < 0:
            # The monotonic clock restarts at boot but the file cache keeps its keys: read as
            # time owed, it would put a host off for a whole uptime.
            return self.capacity
        return max(0.0, min(self.capacity, tokens + elapsed * self.rate))

    def has_room(self, host: str) -> bool:
        """Whether ``host`` could be asked now, without spending anything."""
        return self._left(self._key(host), time.monotonic()) >= 1

    def hold(self, authority: str, *, asked: int = 0) -> None:
        """Ask nothing of ``authority`` for a while, or for the ``asked`` seconds it wants."""
        cache.set(
            f"{self._namespace}:held:{authority}",
            1,
            max(HOLD_SECONDS, min(asked, HOLD_ASKED_MAX)),
        )

    def is_held(self, authority: str) -> bool:
        if self._beside is not None and self._beside.is_held(authority):
            return True
        return cache.get(f"{self._namespace}:held:{authority}") is not None

    def consume(self, host: str) -> tuple[bool, float, float]:
        """Spend one request on ``host``: ``(allowed, seconds to wait, tokens left)``."""
        key = self._key(host)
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

    def charge(self, host: str, seconds: float) -> None:
        """Count what an answer from ``host`` took of a worker, ``seconds`` in all."""
        over = seconds - ANSWER_FREE_SECONDS
        if over <= 0:
            return
        key = self._key(host)
        now = time.monotonic()
        tokens = max(0.0, self._left(key, now) - over)
        cache.set(key, (tokens, now), timeout=self.window or None)

    def admitting(self, host: str) -> Admitting:
        """Return what spends one request on ``host`` each time a walk asks to make one."""
        return Admitting(self, host)


class Admitting:
    """Asked before each request of a walk; ``wait`` holds what the budget said on refusing."""

    def __init__(self, budget: HostBudget, host: str):
        self._budget = budget
        self._host = host
        self.wait: float | None = None

    def __call__(self) -> bool:
        allowed, wait, _left = self._budget.consume(self._host)
        if not allowed:
            self.wait = wait
        return allowed


HOST_BUDGET = HostBudget()
NAMED_BUDGET = HostBudget(NAMED_TOKENS, NAMED_WINDOW, namespace="fedi:hb-named", beside=HOST_BUDGET)


def budget_for(url: str, named_from: str) -> HostBudget:
    """Return what a read of ``url`` draws on, when the words at ``named_from`` named it.

    Only what a site's own words name draws on its own bucket.
    """
    site = site_at(url)
    return HOST_BUDGET if site and site == site_at(named_from) else NAMED_BUDGET
