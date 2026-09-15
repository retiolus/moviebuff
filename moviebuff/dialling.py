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

from urllib.parse import urlparse

import requests
from requests.adapters import DEFAULT_POOLBLOCK, HTTPAdapter
from urllib3.connection import HTTPSConnection
from urllib3.connectionpool import HTTPSConnectionPool
from urllib3.exceptions import ConnectTimeoutError, NewConnectionError


class _CheckedConnection(HTTPSConnection):
    """A connection that goes to a checked address, whatever the name resolves to now."""

    checked_addresses: tuple[str, ...] = ()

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

    def _new_conn(self):
        connection = super()._new_conn()
        connection.checked_addresses = self.checked_addresses
        return connection


class _CheckedAdapter(HTTPAdapter):
    """Mounted for one fetch, so every pool it opens carries that fetch's addresses."""

    def __init__(self, addresses, **kwargs):
        self._addresses = tuple(addresses)
        super().__init__(**kwargs)

    def init_poolmanager(self, connections, maxsize, block=DEFAULT_POOLBLOCK, **pool_kwargs):
        super().init_poolmanager(connections, maxsize, block=block, **pool_kwargs)
        self.poolmanager.pool_classes_by_scheme = {"https": _CheckedPool}

    def get_connection_with_tls_context(self, request, verify, proxies=None, cert=None):
        pool = super().get_connection_with_tls_context(request, verify, proxies, cert)
        pool.checked_addresses = self._addresses
        return pool


def session(addresses) -> requests.Session:
    """Return a session whose every connection goes to one of ``addresses``.

    The pinning itself, for a caller that wants to hold it: one server, several
    requests, and the name asked about none of them.

    Pinned for ``https`` and only ``https``, which is why :func:`request` refuses
    anything else rather than leaving a scheme that would be dialled by name.
    """
    dialling = requests.Session()
    dialling.mount("https://", _CheckedAdapter(addresses))
    return dialling


def request(method: str, url: str, *, addresses, **kwargs) -> requests.Response:
    """Make one request of any verb, dialling ``addresses`` instead of the name.

    A session of its own for each call, the way ``requests.request`` makes one:
    the addresses belong to this call, and a pool kept between calls would hand
    them to whatever the name means by then.

    **A pinned call follows nothing.** A redirect is a second address, and the
    addresses carried here were checked for the first: letting ``requests`` walk
    it hands the walk back to the name, and a hop to ``http://`` leaves the
    pinning altogether, since only ``https`` is mounted above. So redirects are
    off unless a caller says otherwise, and a caller that needs to follow one
    walks it a hop at a time, checking each — see
    ``fedi.utils._follow_to_the_document``.

    The scheme is refused for the same reason it is mounted: what this module
    promises is that the socket goes where the check went, and it can only keep
    that promise over ``https``.
    """
    if urlparse(url).scheme != "https":
        raise requests.exceptions.InvalidURL(f"A pinned call is https only: {url}")
    kwargs.setdefault("allow_redirects", False)
    with session(addresses) as dialling:
        return dialling.request(method, url, **kwargs)


def get(url: str, addresses, **kwargs) -> requests.Response:
    """GET ``url``, dialling ``addresses`` rather than resolving its name again."""
    return request("GET", url, addresses=addresses, **kwargs)
