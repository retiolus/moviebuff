"""Handing one message to whatever push service a browser named.

No Django here, the way nothing in ``connectors/`` imports it: this knows how to
put an encrypted message on the wire and what the answer means, and nothing at
all about who it is for or why.

The body is sealed to the browser's own key before it leaves (RFC 8291), so the
service in the middle carries something it cannot read — which is what makes it
safe to put the words of a notification in it rather than a bare "you have mail".

The one answer worth telling apart from the rest is *gone*: a push service says
404 or 410 when the browser it stood for no longer exists, and that is not a
failure to retry. It is the only way anybody ever learns a device is finished.
"""

from __future__ import annotations

from dataclasses import dataclass
from functools import cache

from py_vapid import Vapid02, VapidException
from pywebpush import WebPushException, webpush

# The same shape connectors/_http.py uses: a short patience for the handshake
# and a longer one for the answer.
TIMEOUT_S = (3.05, 5)

# What a push service answers when the browser behind the address is finished.
GONE = (404, 410)


@dataclass(frozen=True)
class Sent:
    """What came back from one attempt."""

    ok: bool
    status: int | None
    # The address is finished and will never work again. Retrying is pointless
    # and keeping it is worse: it is a row that fails for ever.
    gone: bool
    error: str = ""


@cache
def _throwaway_signer() -> Vapid02:
    signer = Vapid02()
    signer.generate_keys()
    return signer


def accepts_contact(contact: str) -> bool:
    """Say whether the library will sign a message naming ``contact``.

    Asked of the library itself rather than of a pattern copied out of it: it
    refuses an address it does not like with "Missing 'sub'", on every message,
    and a copy of its rule would drift from the rule it applies.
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

    ``contact`` is what the specification calls ``sub``: an address the push
    service can complain to about this server. Some of them refuse a request
    without one.
    """
    try:
        answer = webpush(
            subscription_info={"endpoint": endpoint, "keys": {"p256dh": p256dh, "auth": auth}},
            data=payload,
            vapid_private_key=private_key,
            vapid_claims={"sub": contact} if contact else None,
            ttl=ttl,
            # pywebpush hands its keyword arguments to requests; without this it
            # would wait for ever on a service that has stopped answering.
            timeout=TIMEOUT_S,
        )
    except WebPushException as exc:
        status = getattr(getattr(exc, "response", None), "status_code", None)
        return Sent(ok=False, status=status, gone=status in GONE, error=str(exc)[:500])
    except Exception as exc:  # pragma: no cover - a socket, a DNS answer, a proxy
        return Sent(ok=False, status=None, gone=False, error=f"{type(exc).__name__}: {exc}"[:500])

    status = getattr(answer, "status_code", None)
    if status is None:
        # Some services answer 200 with nothing to read; pywebpush hands back a
        # string rather than a response. Getting that far is success.
        return Sent(ok=True, status=None, gone=False)
    return Sent(ok=200 <= status < 300, status=status, gone=status in GONE)
