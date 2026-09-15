"""The test runner that holds the suite to its own rule: no network in tests.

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
"""

from __future__ import annotations

import ipaddress
import socket

from django.test.runner import DiscoverRunner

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
    """The project's runner: the suite may talk to itself and to nobody else."""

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

    def teardown_test_environment(self, **kwargs):
        socket.getaddrinfo = self._resolver
        super().teardown_test_environment(**kwargs)
