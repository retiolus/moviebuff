"""Fixed-window request budgets shared by every endpoint that spends this server's work.

Not atomic on purpose (a file cache's ``incr`` stretches the window): a bound on work, not access.
"""

from __future__ import annotations

import ipaddress
import time
from urllib.parse import urlencode

from django.conf import settings
from django.core.cache import cache
from django.shortcuts import resolve_url

# Long enough to catch a burst, short enough not to shut out a client throttled by mistake.
WINDOW = 60

# Chain entries read before giving up; nobody runs more proxies than this in front of Django.
MAX_FORWARDED_HOPS = 8


def may_reach_out(request) -> bool:
    """Whether this request may make this server ask another one: only a member's may.

    A per-address budget cannot stand in: one crawler on 70 addresses cost 76,000 TMDB calls a day.
    """
    return request.user.is_authenticated


def log_in_first(href: str) -> str:
    """The address that signs a visitor in and then takes them to ``href``."""
    return f"{resolve_url(settings.LOGIN_URL)}?{urlencode({'next': href})}"


def _address(written: str):
    """Return the address ``written`` spells, or ``None`` if it spells none."""
    text = written.strip()
    if text.startswith("["):
        # RFC 7239 brackets an IPv6 node; an unclosed bracket is an unreadable chain, not an
        # address.
        closing = text.find("]")
        if closing == -1:
            return None
        text = text[1:closing]
    try:
        found = ipaddress.ip_address(text)
    except ValueError:
        # What still holds a colon is host:port; counting the port would give every connection a
        # fresh budget.
        host, separator, port = text.rpartition(":")
        if not separator or ":" in host or not port.isdigit():
            return None
        try:
            found = ipaddress.ip_address(host)
        except ValueError:
            return None
    # A dual-stack socket reports one caller in two spellings (two budgets), and ::ffff:127.0.0.1
    # is in no network declared as 127.0.0.1, so a correct config would read no header.
    return getattr(found, "ipv4_mapped", None) or found


def _declared_networks():
    """Return the networks a forwarded address is believed from, if any."""
    networks = []
    for declared in settings.TRUSTED_PROXIES:
        try:
            network = ipaddress.ip_network(declared.strip())
        except ValueError:
            # Settings refuse unreadable entries: dropping a hand-written one narrows trust.
            continue
        if network.prefixlen == 0:
            continue
        networks.append(network)
    return networks


def client_address(request) -> str:
    """Return the address this request's budgets are counted against.

    Headers are read only behind a declared proxy; a failure falls back to the socket, never to "".
    """
    peer = request.META.get("REMOTE_ADDR", "")
    networks = _declared_networks()
    if not networks:
        return peer
    known = _address(peer)
    if known is None:
        return peer
    if not any(known in network for network in networks):
        return str(known)
    chain = request.META.get("HTTP_X_FORWARDED_FOR", "").split(",")
    # Right to left: each proxy appends what it saw, so the left is the caller's own claim.
    for written in reversed(chain[-MAX_FORWARDED_HOPS:]):
        hop = _address(written)
        if hop is None:
            return str(known)
        if not any(hop in network for network in networks):
            return str(hop)
    return str(known)


def within_budget(namespace: str, subject, budget: int, *, window: int = WINDOW) -> bool:
    """Whether ``subject`` may spend one more of ``budget`` in this window.

    A missing subject is let through: refusing it would turn a missing header into an outage.
    """
    if not subject:
        return True
    # Window counted from the first call: an expiry that moved with each call never runs out.
    key = f"{namespace}:{subject}:{int(time.time()) // window}"
    spent = cache.get(key, 0)
    if spent >= budget:
        return False
    cache.set(key, spent + 1, window)
    return True


def within_rolling_budget(
    namespace: str, subject, budget: int, *, window: int, spend: bool = True
) -> bool:
    """Whether ``subject`` has spent fewer than ``budget`` in the last ``window`` seconds.

    For small hourly budgets, where a fixed window lets twice the budget through around its edge.
    ``spend=False`` only looks.
    """
    if not subject:
        return True
    key = f"{namespace}:{subject}"
    now = time.time()
    recent = [spent for spent in cache.get(key, []) if spent > now - window]
    if len(recent) >= budget:
        return False
    if spend:
        cache.set(key, [*recent, now], window)
    return True
