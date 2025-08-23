import base64
import hashlib
import json
import logging
from email.utils import formatdate
from urllib.parse import urlparse, urlunparse

import requests
from django.conf import settings
import time
from moviebuff.logs import log_evt
from cryptography.hazmat.primitives import hashes
from cryptography.hazmat.primitives.asymmetric import padding
from cryptography.hazmat.primitives.serialization import (
    load_pem_private_key,
    load_pem_public_key,
)


def absolute_url(path: str) -> str:
    """Return an absolute HTTPS URL for ``path`` using ``ACTIVITYPUB_DOMAIN``.

    Parameters
    ----------
    path: str
        The path portion beginning with ``/``.
    """
    base = settings.ACTIVITYPUB_DOMAIN.rstrip("/")
    if not path.startswith("/"):
        path = "/" + path
    return f"{base}{path}"


def normalize_ap_id(ap_id: str) -> str:
    """Normalize ActivityPub IDs for comparison.

    Lowercase the host and strip any trailing slash from the path while
    preserving the original scheme.
    """
    parsed = urlparse(ap_id)
    netloc = parsed.netloc.lower()
    path = parsed.path.rstrip("/")
    return urlunparse(
        (parsed.scheme, netloc, path, parsed.params, parsed.query, parsed.fragment)
    )


def same_host_path(url_a: str, url_b: str) -> bool:
    """Check whether two URLs share the same host and path.

    The comparison is case-insensitive and ignores the URL scheme, port numbers
    and any trailing slash. This is useful when validating that an ActivityPub
    object refers to the expected local actor.
    """
    parsed_a = urlparse(url_a)
    parsed_b = urlparse(url_b)
    host_a = (parsed_a.hostname or "").lower()
    host_b = (parsed_b.hostname or "").lower()
    path_a = parsed_a.path.rstrip("/").lower()
    path_b = parsed_b.path.rstrip("/").lower()
    return host_a == host_b and path_a == path_b


class HttpSignatureError(Exception):
    """Raised when an HTTP signature cannot be verified."""


def fetch_actor(actor_id: str) -> dict:
    """Fetch a remote actor and return its JSON data."""
    headers = {
        "Accept": "application/activity+json",
        "User-Agent": settings.ACTIVITYPUB_USER_AGENT,
    }
    log_evt(
        "actor.fetch.start",
        remote_actor=actor_id,
        target_url=actor_id,
        timeout_s=10,
    )
    start = time.monotonic()
    error_class = error_msg = None
    try:
        response = requests.get(actor_id, headers=headers, timeout=10)
        status = response.status_code
        response.raise_for_status()
    except requests.RequestException as exc:
        status = getattr(getattr(exc, "response", None), "status_code", None)
        error_class = exc.__class__.__name__
        error_msg = str(exc)
        elapsed_ms = int((time.monotonic() - start) * 1000)
        log_evt(
            "actor.fetch.result",
            remote_actor=actor_id,
            status=status,
            ok=False,
            elapsed_ms=elapsed_ms,
            error_type=error_class,
            error_message=error_msg,
        )
        msg = f"Error fetching actor {actor_id}: {exc}"
        raise HttpSignatureError(msg) from exc
    elapsed_ms = int((time.monotonic() - start) * 1000)
    log_evt(
        "actor.fetch.result",
        remote_actor=actor_id,
        status=status,
        ok=True,
        elapsed_ms=elapsed_ms,
    )
    return response.json()


def parse_signature_header(header: str) -> dict:
    parts = header.split(",")
    params = {}
    for part in parts:
        if "=" not in part:
            continue
        k, v = part.strip().split("=", 1)
        params[k] = v.strip("\"")
    return params


def verify_http_signature(request) -> tuple[dict, str]:
    """Verify the HTTP signature of an incoming request.

    Returns the remote actor JSON and ``keyId`` on success.
    """
    sig_header = request.headers.get("Signature")
    if not sig_header:
        raise HttpSignatureError("Missing Signature header")
    params = parse_signature_header(sig_header)
    key_id = params.get("keyId")
    headers_list = params.get("headers", "").split()
    signature_b64 = params.get("signature")
    if not key_id or not headers_list or not signature_b64:
        raise HttpSignatureError("Invalid Signature header")

    # Build the signed string
    signed_parts = []
    for header in headers_list:
        if header == "(request-target)":
            value = f"{request.method.lower()} {request.get_full_path()}"
        else:
            value = request.headers.get(header)
            if value is None:
                raise HttpSignatureError(f"Missing header {header}")
        signed_parts.append(f"{header}: {value}")
    signed_string = "\n".join(signed_parts)

    # Fetch actor to get public key
    actor_id = key_id.split("#", 1)[0]
    try:
        actor_data = fetch_actor(actor_id)
    except HttpSignatureError as exc:
        # Re-raise so callers handle signature failures uniformly
        raise HttpSignatureError(str(exc)) from exc
    public_key_pem = actor_data.get("publicKey", {}).get("publicKeyPem")
    if not public_key_pem:
        raise HttpSignatureError("No public key")
    public_key = load_pem_public_key(public_key_pem.encode())

    # Verify signature
    signature = base64.b64decode(signature_b64)
    try:
        public_key.verify(
            signature,
            signed_string.encode(),
            padding.PKCS1v15(),
            hashes.SHA256(),
        )
    except Exception as exc:
        raise HttpSignatureError("Bad signature") from exc

    digest_header = request.headers.get("Digest")
    if not digest_header:
        raise HttpSignatureError("Missing Digest header")
    body_digest = base64.b64encode(hashlib.sha256(request.body).digest()).decode()
    expected = f"SHA-256={body_digest}"
    digest_ok = digest_header == expected
    if not digest_ok:
        raise HttpSignatureError("Bad digest")

    return actor_data, key_id


def build_signed_headers(actor, url: str, body: bytes) -> tuple[dict, str]:
    """Build headers with HTTP signatures for an outgoing request."""
    parsed = urlparse(url)
    host = parsed.netloc
    path = parsed.path or "/"
    date = formatdate(timeval=None, localtime=False, usegmt=True)
    digest = base64.b64encode(hashlib.sha256(body).digest()).decode()
    signed_string = (
        f"(request-target): post {path}\n"
        f"host: {host}\n"
        f"date: {date}\n"
        f"digest: SHA-256={digest}"
    )
    private_key = load_pem_private_key(actor.private_key_pem.encode(), password=None)
    signature = base64.b64encode(
        private_key.sign(signed_string.encode(), padding.PKCS1v15(), hashes.SHA256())
    ).decode()
    headers = {
        "Host": host,
        "Date": date,
        "Digest": f"SHA-256={digest}",
        "Signature": (
            f'keyId="{actor.actor_id}#main-key",algorithm="rsa-sha256",'
            f'headers="(request-target) host date digest",signature="{signature}"'
        ),
        "Content-Type": "application/activity+json",
        "User-Agent": settings.ACTIVITYPUB_USER_AGENT,
    }
    return headers, signed_string


def post_activity(actor, url: str, activity: dict):
    """Send ``activity`` to ``url`` signed as ``actor``.

    Returns the :class:`requests.Response` object so callers can inspect
    the status code and body.
    """
    body = json.dumps(activity).encode()
    headers, _ = build_signed_headers(actor, url, body)
    logger = logging.getLogger("fedi.http")
    parsed = urlparse(url)
    start = time.monotonic()
    error_class = error_msg = None
    try:
        resp = requests.post(url, data=body, headers=headers, timeout=10)
        status = resp.status_code
    except Exception as exc:  # pragma: no cover - network errors
        resp = None
        status = None
        error_class = exc.__class__.__name__
        error_msg = str(exc)
    elapsed_ms = int((time.monotonic() - start) * 1000)
    log_evt(
        "http.post",
        logger=logger,
        target_host=parsed.netloc,
        target_url=url,
        http_status=status,
        elapsed_ms=elapsed_ms,
        key_id=f"{actor.actor_id}#main-key",
        error_class=error_class,
        error_msg=error_msg,
    )
    return resp

