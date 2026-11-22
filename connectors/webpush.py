"""Hand one encrypted message (RFC 8291) to a browser's push service; no Django.

A 404/410 means *gone*: the device is finished, do not retry.
"""

from __future__ import annotations

from dataclasses import dataclass
from functools import cache

from py_vapid import Vapid02, VapidException
from pywebpush import WebPushException, webpush

# Same shape as connectors/_http.py: short connect patience, longer read.
TIMEOUT_S = (3.05, 5)

# Answered when the browser behind the address is finished.
GONE = (404, 410)


@dataclass(frozen=True)
class Sent:
    """What came back from one attempt."""

    ok: bool
    status: int | None
    # The address will never work again: drop it, do not retry.
    gone: bool
    error: str = ""


@cache
def _throwaway_signer() -> Vapid02:
    signer = Vapid02()
    signer.generate_keys()
    return signer


def accepts_contact(contact: str) -> bool:
    """Say whether the library will sign a message naming ``contact``.

    Asked of the library itself: it refuses some addresses with "Missing 'sub'" on every message.
    """
    try:
        _throwaway_signer().sign({"sub": contact, "aud": "https://push.invalid"})
    except VapidException:
        return False
    return True


def deliver(
    *,
    endpoint: str,
    p256dh: str,
    auth: str,
    payload: str,
    private_key: str,
    contact: str,
    ttl: int,
) -> Sent:
    """Put one message on the wire. Never raises.

    ``contact`` is the specification's ``sub``; some services refuse a request without one.
    """
    try:
        answer = webpush(
            subscription_info={"endpoint": endpoint, "keys": {"p256dh": p256dh, "auth": auth}},
            data=payload,
            vapid_private_key=private_key,
            vapid_claims={"sub": contact} if contact else None,
            ttl=ttl,
            # pywebpush passes this to requests; without it a silent service blocks forever.
            timeout=TIMEOUT_S,
        )
    except WebPushException as exc:
        status = getattr(getattr(exc, "response", None), "status_code", None)
        return Sent(ok=False, status=status, gone=status in GONE, error=str(exc)[:500])
    except Exception as exc:  # pragma: no cover - a socket, a DNS answer, a proxy
        return Sent(ok=False, status=None, gone=False, error=f"{type(exc).__name__}: {exc}"[:500])

    status = getattr(answer, "status_code", None)
    if status is None:
        # Some services answer 200 with nothing: pywebpush then returns a string, which is
        # success.
        return Sent(ok=True, status=None, gone=False)
    return Sent(ok=200 <= status < 300, status=status, gone=status in GONE)
