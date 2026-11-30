"""Test runner: no network, and no cache or language inherited from the test before.

A test reaching a peer fails naming the host; inherited cache guards would silently skip branches.
"""

from __future__ import annotations

import ipaddress
import socket

from django.conf import settings
from django.core.cache import caches
from django.test import SimpleTestCase
from django.test.runner import DiscoverRunner
from django.utils import translation

# Names that mean this machine.
OURSELVES = {"localhost", "localhost.localdomain", "testserver", ""}


class NoNetworkError(socket.gaierror):
    """Raised instead of resolving a name the suite has no business resolving.

    A subclass of the resolver's failure: code under test sees a name that leads nowhere.
    """


def _empty_caches() -> None:
    for cache in caches.all(initialized_only=True):
        cache.clear()


def _is_ours(host) -> bool:
    name = str(host).strip("[]").lower()
    if name in OURSELVES:
        return True
    try:
        return ipaddress.ip_address(name).is_loopback
    except ValueError:
        return False


class NoNetworkRunner(DiscoverRunner):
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

        # Runs every Django test case through this call: after setUpClass (class priming stays per
        # class), before setUp.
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
