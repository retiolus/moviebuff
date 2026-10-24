"""The test runner that holds the suite to its own rules.

The first is that there is no network in tests.

``AGENTS.md`` §10 has always said it, and saying it was all that enforced it. A
suite that reaches out fails differently on a laptop, on a server and on a
machine whose resolver answers every name — and the last of those is not a
slower test, it is a signed request delivered to a stranger. Names like
``peer.test`` and ``peer.example`` are reserved for documentation (RFC2606,
RFC6761) precisely so that nothing answers for them, which is a promise about
the internet and not about the network a test happens to run on.

So the resolver is closed here rather than trusted. A test that means to reach a
peer says so by mocking one — every fetch in this project is written to be
mocked at the door it dials — and a test that reaches out without meaning to
fails on the spot, with the host it wanted in the message, instead of quietly
waiting out a timeout.

What stays open is the loopback: the database, the live test server, and
anything else this machine says to itself.

The second is that a test begins where every other test began. The cache is
process-wide and outlives the transaction a test is rolled back by, so a key
written in one module is still sitting there in the next — and what reads it is
rarely a value a test asserts on. It is a guard: the debounce deciding whether an
entry is published a second time, the cooldown deciding whether opening a
calendar queues a pass over the shelves, a spent rate-limit budget. Inherited,
they say no, and nothing fails: the run simply stops exercising the branch the
test was written for, and which branch it takes depends on what ran before it.

A suite can defend itself by clearing the cache in its own ``setUp``, and
several here do, but that is a rule kept by whoever remembers it and paid for by
every suite that does not. So it is kept here instead, once, for every test
written and every test yet to be written.

The language is the same kind of inheritance. A request in French activates
French for the thread, and nothing puts it back: the next test to draw anything
without a request of its own read it in French, and the facts panel printed
"Japonais" and "465 516 248 $" or not depending on which test ran before it. So
every test begins in the site's default language too.
"""

from __future__ import annotations

import ipaddress
import socket

from django.conf import settings
from django.core.cache import caches
from django.test import SimpleTestCase
from django.test.runner import DiscoverRunner
from django.utils import translation

# Names that mean this machine. Anything else is somebody else.
OURSELVES = {"localhost", "localhost.localdomain", "testserver", ""}


class NoNetworkError(socket.gaierror):
    """Raised instead of resolving a name the suite has no business resolving.

    A subclass of the resolver's own failure, so the code under test treats it
    as the answer it already knows how to handle — a name that leads nowhere —
    rather than as a crash of its own. The suite still fails, because the test
    asserting a fetch then gets nothing back; it just fails saying which host
    was asked for.
    """


def _empty_caches() -> None:
    """Throw away everything the caches this process has opened are holding."""
    for cache in caches.all(initialized_only=True):
        cache.clear()


def _is_ours(host) -> bool:
    """Whether ``host`` is this machine, by name or by address."""
    name = str(host).strip("[]").lower()
    if name in OURSELVES:
        return True
    try:
        return ipaddress.ip_address(name).is_loopback
    except ValueError:
        return False


class NoNetworkRunner(DiscoverRunner):
    """The project's runner: the suite talks to itself alone, and inherits nothing."""

    def setup_test_environment(self, **kwargs):
        super().setup_test_environment(**kwargs)
        resolve = socket.getaddrinfo

        def resolving(host, port, *args, **kwargs):
            if _is_ours(host):
                return resolve(host, port, *args, **kwargs)
            raise NoNetworkError(
                f"No network in tests (AGENTS.md §10): something asked the resolver "
                f"for {host!r}. Mock the fetch that dials it."
            )

        self._resolver = resolve
        socket.getaddrinfo = resolving

        # Every Django test case is run through this one call, which is what
        # makes the rule hold for a suite that has never heard of it. Later than
        # setUpClass, so what a class primes once does not reach its second
        # test; earlier than setUp, so what a test primes for itself stands.
        run = SimpleTestCase.__call__

        def running(case, result=None):
            _empty_caches()
            translation.activate(settings.LANGUAGE_CODE)
            run(case, result)

        self._case_call = run
        SimpleTestCase.__call__ = running

    def teardown_test_environment(self, **kwargs):
        SimpleTestCase.__call__ = self._case_call
        socket.getaddrinfo = self._resolver
        super().teardown_test_environment(**kwargs)
