"""How many requests this server may make of one site in a window, shared by every reader.

A token bucket per site, kept in the cache so that every worker draws on the same
one: the refresher, the revalidation sweep and the reading of a peer's lists all
ask the same server, and a budget each would multiply what it is asked. A site
and not a host, since a name below one's own costs nothing to mint.

What another site's words name is read from a second, smaller bucket of the named
site's (:data:`NAMED_BUDGET`), so that naming an address spends nothing that site's
own accounts need, and it is still asked only so much whoever does the naming.
"""

from __future__ import annotations

import ipaddress
import time
from urllib.parse import urlparse

from django.conf import settings
from django.core.cache import cache

from fedi.models import host_name

# How long an address that could not answer for a document is left alone: a walk over
# a page of notes naming it would otherwise find out once per note. It may ask for
# longer, up to what the slowest retry of a held entry waits, or that entry would run
# out of tries inside one answer.
HOLD_SECONDS = 2 * 60
HOLD_ASKED_MAX = 30 * 60

# How much of a site another site's words may ask for: no more than a few a minute,
# however many senders there are, since a name to send from costs nothing to mint.
NAMED_TOKENS = 10
NAMED_WINDOW = 5 * 60

# Every second an answer holds a worker past this one costs a request more. Tokens
# alone count requests, and a server answering each just inside its time limit spends
# ten a minute, its refill for ever, holding a worker all the while.
ANSWER_FREE_SECONDS = 1


# Second levels a country's registry sells names under, as in ``example.co.uk``.
_SOLD_UNDER = frozenset({"ac", "co", "com", "edu", "gov", "ne", "net", "or", "org"})


def site_of(host: str) -> str:
    """Return the name ``host`` is registered under, or near enough to it.

    Its last two labels, or three under a country's ``co.uk`` or ``com.au``:
    what one operator holds every name below of, so that minting hosts does not
    mint shares. Without a list of public suffixes this is a guess, and one that
    errs towards grouping: two servers under one shared suffix share a site.
    Spelled as :func:`fedi.models.host_name` spells a server, so that a dot on
    the end, a capital or a name in Unicode is the same site as its plain form.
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

    What a hold is on: a closed port or a dead name below a site says nothing about
    the rest of it, and on a shared suffix what one customer asks is for that customer.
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

    ``namespace`` keeps one budget's keys from another's, and an address on hold in
    ``beside`` is on hold in this one as well.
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
            # The monotonic clock starts again at boot and the file cache keeps its
            # keys across one: read as time owed, a whole uptime puts a host off by
            # as long, and a read refused then writes the far date on its row.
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

    A site's own bucket only for what that site's own words name: anybody else's, and
    words nobody can place, draw on the bucket for naming.
    """
    site = site_at(url)
    return HOST_BUDGET if site and site == site_at(named_from) else NAMED_BUDGET
