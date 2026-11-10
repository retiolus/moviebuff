"""Dial the addresses a fetch has already checked, rather than the name again.

Checking an address and then handing the name to ``requests`` asks the resolver
twice, and nothing makes the two answers agree. A peer that answers publicly
when it is checked and privately when it is dialled is standing inside this
server's network holding a document we would read as its own — DNS rebinding —
and no amount of checking closes it, because an address that was public a
moment ago is a fact about a moment ago.

What closes it is not asking twice. The addresses the check approved are
carried down to the socket and dialled as written, in the order the resolver
gave them, so a peer whose first record is unreachable is reached at its second
exactly as before. Everything else on the request stays the name: the ``Host``
header a virtual host routes on, the SNI a shared certificate is chosen by, and
the name that certificate is then matched against. Only where the packets go is
decided here.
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
    """A connection that goes to a checked address, whatever the name resolves to now."""

    checked_addresses: tuple[str, ...] = ()
    # When the whole exchange has to be over, on the monotonic clock: a timeout
    # bounds each read from the socket, so a peer sending its headers a byte at a
    # time is otherwise waited on for as long as it keeps sending.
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
            # The plain socket's own call: an SSLSocket's would drop its TLS state
            # under the thread still reading through it.
            socket.socket.shutdown(sock, socket.SHUT_RDWR)
        except OSError:
            # Closed meanwhile, or between its TCP and its TLS socket: `connect`
            # sees the flag.
            pass

    def close(self):
        if self._watchdog is not None:
            self._watchdog.cancel()
        super().close()

    def _new_conn(self):
        if not self.checked_addresses:
            # Fail closed. Reaching here with nothing to dial means the pinning
            # below has come unwired — a `requests` release that names its hooks
            # differently, most likely — and falling back on the name is the
            # hole this module exists to close, quietly.
            raise NewConnectionError(self, "No checked address to dial")
        # urllib3 dials `_dns_host`, and reads `host` — the Host header, the
        # SNI, the name the certificate is matched against — only after this
        # returns. So the name is put back before anyone else looks at it.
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
    """A pool that hands every connection it opens the addresses to dial."""

    ConnectionCls = _CheckedConnection
    checked_addresses: tuple[str, ...] = ()
    deadline: float | None = None

    def _new_conn(self):
        connection = super()._new_conn()
        connection.checked_addresses = self.checked_addresses
        connection.deadline = self.deadline
        return connection


class _CheckedAdapter(HTTPAdapter):
    """Mounted for one fetch, so every pool it opens carries that fetch's addresses."""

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

    ``Session.send`` works that out even with redirects off, and to release the
    socket first reads the answer's whole body, inflated, whatever ``stream`` says.
    A small compressed answer naming a ``Location`` would kill the worker before
    anyone had seen its status. Whoever walks a redirect reads the header itself.
    """

    def get_redirect_target(self, resp):
        return None


def session(addresses, within: float | None = None) -> requests.Session:
    """Return a session whose every connection goes to one of ``addresses``.

    The pinning itself, for a caller that wants to hold it: one server, several
    requests, and the name asked about none of them. Given ``within``, each
    request's connection is shut that many seconds after it was asked for, its
    headers and its body included.

    Pinned for ``https`` and only ``https``, which is why :func:`request` refuses
    anything else rather than leaving a scheme that would be dialled by name.
    """
    dialling = _FollowingNothing()
    dialling.mount("https://", _CheckedAdapter(addresses, within))
    return dialling


def request(
    method: str, url: str, *, addresses, within: float | None = None, **kwargs
) -> requests.Response:
    """Make one request of any verb, dialling ``addresses`` instead of the name.

    A session of its own for each call, the way ``requests.request`` makes one:
    the addresses belong to this call, and a pool kept between calls would hand
    them to whatever the name means by then.

    **A pinned call follows nothing.** A redirect is a second address, and the
    addresses carried here were checked for the first: letting ``requests`` walk
    it hands the walk back to the name, and a hop to ``http://`` leaves the
    pinning altogether, since only ``https`` is mounted above. So no call follows
    one, whatever it passes as ``allow_redirects``, and a caller that needs to walks
    it a hop at a time, checking each — see ``fedi.utils._follow_to_the_document``.

    The scheme is refused for the same reason it is mounted: what this module
    promises is that the socket goes where the check went, and it can only keep
    that promise over ``https``.

    ``within`` bounds the whole exchange in seconds, as :func:`session` says; a
    cut one raises a :class:`requests.RequestException` like any broken one.
    """
    if urlparse(url).scheme != "https":
        raise requests.exceptions.InvalidURL(f"A pinned call is https only: {url}")
    kwargs.setdefault("allow_redirects", False)
    with session(addresses, within) as dialling:
        return dialling.request(method, url, **kwargs)


def get(url: str, addresses, **kwargs) -> requests.Response:
    """GET ``url``, dialling ``addresses`` rather than resolving its name again."""
    return request("GET", url, addresses=addresses, **kwargs)
