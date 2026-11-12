"""One budget, counted the same way wherever a client can make this server work.

Several endpoints here guard the same kind of thing: a request that costs this
server an outbound fetch, a row, or a queued task, and which a client is
therefore in a position to spend on our behalf. Each of them wants the same
counter — a fixed window of one minute, an allowance, a refusal once it is
spent — and differs only in what it counts per and in how much it allows. Those
two differences are arguments; the counting is not, and it lives here so that
no endpoint has to hold an opinion of its own about how a minute is measured.
A budget counted in a few dozen an hour at most is the exception: a fixed window
of an hour lets it through twice around the hour's edge, so it is counted over
the hour before now by :func:`within_rolling_budget`.

What is counted per is the caller's to name, because the callers do not agree
and should not. The federated inbox, the rating strips, the catalogue search and
the address lookup behind it each count per client address, since that is all an
anonymous caller is — and which address that is, once something in front of this
server has written it down, is one question rather than four, so
:func:`client_address` answers it here. A library pull counts per member, because
a member's own credential and a member's own import are what it spends. The
media-server hook counts per connection: a member's server sits behind whatever
address their home connection happens to have that week, and the connection is
the thing whose rows and tasks a burst actually costs.

The counter is deliberately not atomic. Django's ``incr`` would be, on a backend
that implements it natively, but this server runs a file-backed cache in
production, whose ``incr`` is a read and a write at the *default* timeout —
which would quietly turn a window of one minute into a lockout of five. A read
and a write with the window said out loud is the shape that survives the
backend. Two requests arriving together can each read the same figure and each
spend it, so a budget may overrun by a little under load; that costs nothing,
because this is a bound on how much work a client can ask for, not an access
control. The access controls are elsewhere, and each of them says so where it
stands.
"""

from __future__ import annotations

import ipaddress
import time
from urllib.parse import urlencode

from django.conf import settings
from django.core.cache import cache
from django.shortcuts import resolve_url

# Long enough that a burst is what it catches rather than ordinary use, short
# enough that a client throttled by mistake is not shut out for an afternoon.
WINDOW = 60

# How far back along a forwarded chain this reads before giving up. Nobody puts
# eight proxies in front of a Django server, and a run longer than that is not
# one anybody here could have declared. How long the header itself may be is
# already gunicorn's business and nginx's, so this bounds the parsing and not the
# request, and a second ceiling on the request does not belong here.
MAX_FORWARDED_HOPS = 8


def may_reach_out(request) -> bool:
    """Whether this request may have this server ask anything of another one.

    Only a member's may. A visitor reads what this server already holds: no call
    to TMDB, to a ratings source or to another server of the Fediverse, inline or
    queued. A budget per address cannot stand in for this rule: a crawler spread
    over seventy addresses read 76,000 people's pages in a day, each one a call
    to TMDB on a key both servers share.
    """
    return request.user.is_authenticated


def log_in_first(href: str) -> str:
    """The address that signs a visitor in and then takes them to ``href``."""
    return f"{resolve_url(settings.LOGIN_URL)}?{urlencode({'next': href})}"


def _address(written: str):
    """Return the address ``written`` spells, or ``None`` if it spells none."""
    text = written.strip()
    if text.startswith("["):
        # RFC 7239 brackets an IPv6 node so that its own colons cannot be read as
        # a port, and the proxies that know the shape write it into
        # X-Forwarded-For too. A bracket never closed is a chain that cannot be
        # read, not an address to guess the rest of.
        closing = text.find("]")
        if closing == -1:
            return None
        text = text[1:closing]
    try:
        found = ipaddress.ip_address(text)
    except ValueError:
        # A bare IPv6 address has already parsed above, so whatever is left
        # holding a colon is host:port, which some gateways write. The port is
        # not identity: counted, one caller would be handed a fresh budget on
        # every connection, which is on every request.
        host, separator, port = text.rpartition(":")
        if not separator or ":" in host or not port.isdigit():
            return None
        try:
            found = ipaddress.ip_address(host)
        except ValueError:
            return None
    # One caller reaching a dual-stack socket is reported one way or the other
    # depending on which end is speaking, and two spellings of one caller are two
    # budgets. Worse, an address written ::ffff:127.0.0.1 is in no network
    # anybody declared as 127.0.0.1, so without this a server configured
    # correctly reads no header at all and says nothing about it.
    return getattr(found, "ipv4_mapped", None) or found


def _declared_networks():
    """Return the networks a forwarded address is believed from, if any."""
    networks = []
    for declared in settings.TRUSTED_PROXIES:
        try:
            network = ipaddress.ip_network(declared.strip())
        except ValueError:
            # The settings module refuses to start on an entry it cannot read, so
            # arriving here means something wrote one by hand. Dropping it
            # narrows what is trusted, which is the safe direction of the two;
            # raising would turn one typo into a 500 on six endpoints, and a
            # request being served is not where a configuration error belongs.
            continue
        if network.prefixlen == 0:
            continue
        networks.append(network)
    return networks


def client_address(request) -> str:
    """Return the address this request's budgets are counted against.

    The socket is the answer unless a proxy has been named, and it is handed back
    exactly as it arrived — unparsed, uncanonicalised, empty if the request
    carried none. A server with nothing in front of it therefore counts what it
    has always counted, and a server that has not been told about its proxy keeps
    the one shared counter it has had all along rather than quietly believing a
    field a caller filled in.

    Where a proxy is named, the socket is checked against it *first*, before any
    header is looked at, and that check is the whole of the security here. A
    request that did not come from a declared proxy is counted against itself and
    its header is never read, so what a caller may claim about itself is bounded
    by where it can make a connection appear to come from. Name the loopback and
    that line is drawn around the machine rather than around the proxy: whatever
    else on the same host forwards to this application is on the trusted side of
    it, which is the reason the list is the operator's to keep narrow.

    From a declared proxy the chain is read from the right. Each proxy appends
    the address it took the connection from, so the rightmost entry was written
    by the one that opened this connection and everything left of it is whatever
    the caller sent before the chain reached anybody we know. Walking leftwards
    while the entries are proxies we named, and stopping at the first that is
    not, gives back the nearest address the declared chain vouches for. An entry
    spelling no address stops the walk rather than being stepped over: at that
    position it was written by our own proxy, which is declining to name the
    caller, and stepping over it would read an entry the caller could have
    written.

    Every path that finds no address falls back to the socket, never to the empty
    string. :func:`within_budget` lets a subject it cannot count through, so a
    caller able to garble a header into no answer at all would lift every limit
    here at once; the worst a broken chain may cost is the counter this server
    had yesterday.

    An IPv6 caller holds a prefix rather than an address and rotates within it
    for nothing; this counts the address presented, which is a bound on a
    careless caller and not on a determined one.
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
    for written in reversed(chain[-MAX_FORWARDED_HOPS:]):
        hop = _address(written)
        if hop is None:
            return str(known)
        if not any(hop in network for network in networks):
            return str(hop)
    return str(known)


def within_budget(namespace: str, subject, budget: int, *, window: int = WINDOW) -> bool:
    """Whether ``subject`` may spend one more of ``budget`` in this window.

    ``namespace`` keeps one caller's count out of another's: two budgets sharing a
    key would throttle each other, and the client would be refused by a quota it
    never spent.

    A subject of ``None`` or an empty string is not one this can count — an
    address the request never carried, most often — and is let through rather
    than refused. Refusing it would turn a missing header into an outage; letting
    it through leaves the endpoint's own limits standing, which is where a caller
    with no identity should be stopped anyway.
    """
    if not subject:
        return True
    # Counted per window, not from the last call: a count whose expiry moved
    # with every call would never run out for a caller who keeps calling, and a
    # peer delivering once a minute would be refused for good after thirty.
    key = f"{namespace}:{subject}:{int(time.time()) // window}"
    spent = cache.get(key, 0)
    if spent >= budget:
        return False
    cache.set(key, spent + 1, window)
    return True


def within_rolling_budget(namespace: str, subject, budget: int, *, window: int) -> bool:
    """Whether ``subject`` has spent fewer than ``budget`` in the last ``window`` seconds.

    For a budget of a few dozen an hour at most, where the fixed window of
    :func:`within_budget` is too coarse: it lets the whole budget through on each
    side of the hour's edge, twice what was meant in a couple of minutes. Each spend is remembered
    by its time instead, so the count is of the hour before now, whenever now is.
    Only fit for small budgets — the times are kept, not a figure.
    """
    if not subject:
        return True
    key = f"{namespace}:{subject}"
    now = time.time()
    recent = [spent for spent in cache.get(key, []) if spent > now - window]
    if len(recent) >= budget:
        return False
    cache.set(key, [*recent, now], window)
    return True
