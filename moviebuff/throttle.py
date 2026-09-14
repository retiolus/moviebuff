"""One budget, counted the same way wherever a client can make this server work.

Several endpoints here guard the same kind of thing: a request that costs this
server an outbound fetch, a row, or a queued task, and which a client is
therefore in a position to spend on our behalf. Each of them wants the same
counter — a fixed window of one minute, an allowance, a refusal once it is
spent — and differs only in what it counts per and in how much it allows. Those
two differences are arguments; the counting is not, and it lives here so that
no endpoint has to hold an opinion of its own about how a minute is measured.

What is counted per is the caller's to name, because the callers do not agree
and should not. The federated inbox, the rating strips, the catalogue search and
the address lookup behind it each count per client address, since that is all an
anonymous caller is. A library pull counts per member, because a member's own
credential and a member's own import are what it spends. The media-server hook
counts per connection: a member's server sits behind whatever address their
home connection happens to have that week, and the connection is the thing
whose rows and tasks a burst actually costs.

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

from django.core.cache import cache

# Long enough that a burst is what it catches rather than ordinary use, short
# enough that a client throttled by mistake is not shut out for an afternoon.
WINDOW = 60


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
    key = f"{namespace}:{subject}"
    spent = cache.get(key, 0)
    if spent >= budget:
        return False
    cache.set(key, spent + 1, window)
    return True
