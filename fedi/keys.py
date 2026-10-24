"""The keys peers sign with, and who signed a GET by them, without asking anybody.

A GET is answered inside the request, where nothing may be fetched from
anywhere, so a key is learned out of band and only from its owner: when a
delivery it signed has just verified against it, or when the actor document
that publishes it was read for some other reason. :func:`signer_of` then needs
nothing but the row.
"""

from __future__ import annotations

import base64
import binascii
from urllib.parse import urlparse

from django.conf import settings
from django.db import transaction
from django.http import HttpRequest
from django.utils import timezone

from .models import FediRemoteKey
from .utils import (
    HttpSignatureError,
    actor_spellings,
    check_signature_date,
    key_signed,
    parse_signature_header,
    same_actor,
)

# What a signed GET has to have signed for it to say who is asking: the request
# itself, so it cannot be replayed at another address; the host, so it cannot be
# replayed at another server; and the date, so it cannot be replayed later.
SIGNED_GET_HEADERS = frozenset({"(request-target)", "host", "date"})


def remember_key(key_id: str, owner: str, public_key_pem: str) -> bool:
    """Hold ``owner``'s key under the ``key_id`` its signatures name.

    In place of any other held for them: an actor publishes one key, and one it
    has stopped publishing may be one it stopped trusting. Only a key filed under
    its owner's own address, though: a document naming somebody else's key is
    not taking it over.
    """
    if not (key_id and owner and public_key_pem) or not files_under(key_id, owner):
        return False
    if max(len(key_id), len(owner)) > FediRemoteKey._meta.get_field("key_id").max_length:
        return False
    with transaction.atomic():
        FediRemoteKey.objects.filter(owner__in=actor_spellings(owner)).exclude(
            key_id=key_id
        ).delete()
        FediRemoteKey.objects.update_or_create(
            key_id=key_id,
            defaults={
                "owner": owner,
                "public_key_pem": public_key_pem,
                "learned_at": timezone.now(),
            },
        )
    return True


def remember_published_key(actor_id: str, document: object) -> bool:
    """Hold the key an actor document publishes, when it is that actor's own.

    The document has to be the actor's, read from its address or sent by it, and
    the key must not say it belongs to anybody else: a key a document only
    mentions is not one its subject vouched for.
    """
    if not isinstance(document, dict) or not same_actor(document.get("id"), actor_id):
        return False
    key = document.get("publicKey")
    if not isinstance(key, dict) or not same_actor(key.get("owner") or actor_id, actor_id):
        return False
    return remember_key(key.get("id") or "", document["id"], key.get("publicKeyPem") or "")


def forget_keys(actor_id: str) -> None:
    """Let go of every key held for an actor that is gone, or has a new one."""
    FediRemoteKey.objects.filter(owner__in=actor_spellings(actor_id)).delete()


def files_under(key_id: str, owner: str) -> bool:
    """Whether ``key_id`` is filed under the address of ``owner``.

    As a fragment of it (``…/users/bob#main-key``) or a path below it
    (``…/users/bob/main-key``): every server on the Fediverse files a key one of
    those two ways, and a key filed anywhere else could be anybody's.
    """
    bare = owner.rstrip("/")
    filed = key_id.split("#", 1)[0].rstrip("/")
    return filed == bare or filed.startswith(f"{bare}/")


def stored_key(key_id: str) -> FediRemoteKey | None:
    """Return the key held under ``key_id``, if one is."""
    return FediRemoteKey.objects.filter(key_id=key_id).first() if key_id else None


def signer_of(request: HttpRequest) -> str | None:
    """Return the account that signed a GET, or ``None`` for nobody in particular.

    Anything short of a signature that holds — none at all, a key not held yet, a
    header left out of it, a date out of range — reads as nobody rather than as
    an error. A GET whose signature fails is still a GET, and it may read
    whatever anybody may.

    The request line is tried with its query and without: servers differ on
    which one they sign, and both say the same thing about where the request was
    going. The host is ours, whatever the request claims it was sent to.
    """
    header = request.headers.get("Signature")
    if not header:
        return None
    params = parse_signature_header(header)
    covered = params.get("headers", "date").lower().split()
    if not SIGNED_GET_HEADERS <= set(covered):
        return None
    try:
        signature = base64.b64decode(params.get("signature", ""), validate=True)
        check_signature_date(request.headers.get("Date"))
    except (binascii.Error, ValueError, HttpSignatureError):
        return None
    key = stored_key(params.get("keyId", ""))
    if key is None or not signature:
        return None
    targets = dict.fromkeys([request.get_full_path(), request.path])
    candidates = [_signed_string(request, covered, target) for target in targets]
    if not key_signed(key.public_key_pem, signature, [c for c in candidates if c]):
        return None
    return key.owner


def _signed_string(request, covered, target: str) -> str | None:
    """Return the string a GET to ``target`` signed over ``covered``, if it can be built."""
    host = urlparse(settings.ACTIVITYPUB_DOMAIN).netloc
    parts = []
    for name in covered:
        if name == "(request-target)":
            value = f"{request.method.lower()} {target}"
        elif name == "host":
            value = host
        else:
            value = request.headers.get(name)
            if value is None:
                return None
        parts.append(f"{name}: {value}")
    return "\n".join(parts)
