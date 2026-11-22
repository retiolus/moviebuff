"""Dial the addresses a fetch already checked, rather than the name again (DNS rebinding).

Host, SNI and certificate matching stay on the name; only where the packets go is decided here.
"""

from __future__ import annotations

import socket
import threading
import time
from urllib.parse import urlparse

import requests
from requests.adapters import DEFAULT_POOLBLOCK, HTTPAdapter
from urllib3.connection import HTTPSConnection
from urllib3.connectionpool import HTTPSConnectionPool
from urllib3.exceptions import ConnectTimeoutError, NewConnectionError


class _CheckedConnection(HTTPSConnection):
    checked_addresses: tuple[str, ...] = ()
    # Monotonic deadline for the whole exchange: a timeout bounds each read, so a slow-drip peer is
    # otherwise waited on.
    deadline: float | None = None
    _watchdog: threading.Timer | None = None
    _cut_off = False

    def connect(self):
        if self.deadline is not None and self._watchdog is None:
            self._watchdog = threading.Timer(max(self.deadline - time.monotonic(), 0), self._cut)
            self._watchdog.daemon = True
            self._watchdog.start()
        super().connect()
        if self._cut_off:
            # Past the deadline before there was a socket to shut.
            self.close()
            raise ConnectTimeoutError(self, "The exchange ran past its deadline")

    def _cut(self):
        self._cut_off = True
        sock = self.sock
        if sock is None:
            return
        try:
            # The plain socket's call: an SSLSocket's would drop TLS state under the thread still
            # reading.
            socket.socket.shutdown(sock, socket.SHUT_RDWR)
        except OSError:
            # Closed meanwhile, or between its TCP and TLS socket: `connect` sees the flag.
            pass

    def close(self):
        if self._watchdog is not None:
            self._watchdog.cancel()
        super().close()

    def _new_conn(self):
        if not self.checked_addresses:
            # Fail closed: nothing to dial means the pinning came unwired, and falling back on the
            # name is the hole.
            raise NewConnectionError(self, "No checked address to dial")
        # urllib3 reads `host` (Host header, SNI, certificate name) only after this returns: put the
        # name back.
        written = self._dns_host
        try:
            refused: Exception | None = None
            for address in self.checked_addresses:
                self._dns_host = address
                try:
                    return super()._new_conn()
                except (OSError, ConnectTimeoutError) as error:
                    refused = error
            raise refused
        finally:
            self._dns_host = written


class _CheckedPool(HTTPSConnectionPool):
    ConnectionCls = _CheckedConnection
    checked_addresses: tuple[str, ...] = ()
    deadline: float | None = None

    def _new_conn(self):
        connection = super()._new_conn()
        connection.checked_addresses = self.checked_addresses
        connection.deadline = self.deadline
        return connection


class _CheckedAdapter(HTTPAdapter):
    def __init__(self, addresses, within: float | None = None, **kwargs):
        self._addresses = tuple(addresses)
        self._within = within
        super().__init__(**kwargs)

    def init_poolmanager(self, connections, maxsize, block=DEFAULT_POOLBLOCK, **pool_kwargs):
        super().init_poolmanager(connections, maxsize, block=block, **pool_kwargs)
        self.poolmanager.pool_classes_by_scheme = {"https": _CheckedPool}

    def get_connection_with_tls_context(self, request, verify, proxies=None, cert=None):
        pool = super().get_connection_with_tls_context(request, verify, proxies, cert)
        pool.checked_addresses = self._addresses
        pool.deadline = None if self._within is None else time.monotonic() + self._within
        return pool


class _FollowingNothing(requests.Session):
    """A session that never works out where an answer leads.

    ``Session.send`` inflates the whole body even with redirects off: a zip-bomb kills the worker.
    """

    def get_redirect_target(self, resp):
        return None


def session(addresses, within: float | None = None) -> requests.Session:
    """Return a session whose every connection goes to one of ``addresses``; ``https`` only.

    ``within`` shuts each request's connection that many seconds after it was asked for.
    """
    dialling = _FollowingNothing()
    dialling.mount("https://", _CheckedAdapter(addresses, within))
    return dialling


def request(
    method: str, url: str, *, addresses, within: float | None = None, **kwargs
) -> requests.Response:
    """Make one request of any verb, dialling ``addresses`` instead of the name.

    Follows no redirect, whatever ``allow_redirects`` says: only the first hop was checked.
    """
    if urlparse(url).scheme != "https":
        raise requests.exceptions.InvalidURL(f"A pinned call is https only: {url}")
    kwargs.setdefault("allow_redirects", False)
    with session(addresses, within) as dialling:
        return dialling.request(method, url, **kwargs)


def get(url: str, addresses, **kwargs) -> requests.Response:
    return request("GET", url, addresses=addresses, **kwargs)
