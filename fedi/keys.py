"""The keys peers sign with, and who signed a GET by them, without fetching anything.

A GET is answered inside the request, so a key is learned out of band, only from its owner.
"""

from __future__ import annotations

import base64
import binascii

from django.db import transaction
from django.http import HttpRequest
from django.utils import timezone

from .models import FediRemoteKey
from .utils import (
    HttpSignatureError,
    actor_spellings,
    check_signature_time,
    checked_delivery,
    files_under,
    key_signed,
    parse_signature_header,
    same_actor,
    signature_parameters,
    signed_host_spellings,
    signed_string,
)

# What a signed GET must have signed to say who asks: the request and the host, its time besides.
SIGNED_GET_HEADERS = frozenset({"(request-target)", "host"})


def remember_key(key_id: str, owner: str, public_key_pem: str) -> bool:
    """Hold ``owner``'s key under the ``key_id`` its signatures name.

    Replaces any other held for them, and only a key filed under its owner's own address.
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

    A key a document merely mentions is not one its subject vouched for.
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


def stored_key(key_id: str) -> FediRemoteKey | None:
    """Return the key held under ``key_id``, if one is."""
    return FediRemoteKey.objects.filter(key_id=key_id).first() if key_id else None


def claimed_signer(request: HttpRequest) -> str | None:
    """Return the owner of the key a request's signature names, unchecked, if it is held.

    A first look, never a verdict: anybody may name any key.
    """
    key_id = parse_signature_header(request.headers.get("Signature", "")).get("keyId", "")
    key = stored_key(key_id) if key_id else None
    return key.owner if key else None


def signer_of(request: HttpRequest) -> str | None:
    """Return the account that signed a GET, or ``None`` for nobody in particular.

    Anything short of a valid signature reads as nobody; the host is ours, whatever it claims.
    """
    header = request.headers.get("Signature")
    if not header:
        return None
    try:
        params, covered = signature_parameters(header)
        signature = base64.b64decode(params.get("signature", ""), validate=True)
        check_signature_time(params, covered, request.headers.get("Date"))
    except (binascii.Error, ValueError, HttpSignatureError):
        return None
    if not SIGNED_GET_HEADERS <= set(covered):
        return None
    key = stored_key(params.get("keyId", ""))
    if key is None or not signature:
        return None
    # Servers differ on whether they sign the query: try the path with it and without.
    targets = dict.fromkeys([request.get_full_path(), request.path])
    try:
        candidates = [
            signed_string(request, covered, target=target, host=host, params=params)
            for target in targets
            for host in signed_host_spellings()
        ]
    except HttpSignatureError:
        return None
    if not key_signed(key.public_key_pem, signature, candidates):
        return None
    return key.owner


def held_key_verdict(request: HttpRequest) -> bool | None:
    """Return whether the key held for a delivery's ``keyId`` signed it; ``None`` when none is held.

    Raises :class:`HttpSignatureError` for a held key's delivery that fails before the key: what
    it covers, digest or time. A delivery from a key not held is a worker's to check.
    """
    params = parse_signature_header(request.headers.get("Signature", ""))
    key = stored_key(params.get("keyId", ""))
    if key is None:
        return None
    _, signature, candidates = checked_delivery(request)
    return key_signed(key.public_key_pem, signature, candidates)
