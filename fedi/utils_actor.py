"""Helpers for managing local ActivityPub actors."""

from __future__ import annotations

from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric import rsa
from django.contrib.auth.base_user import AbstractBaseUser
from django.contrib.auth.models import AnonymousUser
from django.core.exceptions import ImproperlyConfigured
from django.db import transaction
from django.urls import reverse

from moviebuff.logs import log_evt
from users.models import UserProfile

from .models import FediActor
from .utils import absolute_url


def actor_of(user: AbstractBaseUser | AnonymousUser | None) -> FediActor | None:
    """The account this server knows ``user`` by, or ``None`` for nobody in particular."""
    return getattr(user, "fediactor", None) if user and user.is_authenticated else None


def canonicalize_local_actor(actor, save=False):
    username = actor.user.username

    def _ensure_https(url: str) -> str:
        # ActivityStreams 2.0 §3.1 mandates absolute IRIs; enforce HTTPS.
        if not url.startswith("https://"):
            raise ImproperlyConfigured("canonicalize_local_actor requires HTTPS URLs")
        return url

    actor.actor_id = _ensure_https(absolute_url(reverse("actor", args=[username])))
    actor.inbox_url = _ensure_https(absolute_url(reverse("inbox", args=[username])))
    actor.outbox_url = _ensure_https(absolute_url(reverse("outbox", args=[username])))
    actor.followers_url = _ensure_https(absolute_url(reverse("followers", args=[username])))
    actor.following_url = _ensure_https(absolute_url(reverse("following", args=[username])))
    if save:
        actor.save(
            update_fields=[
                "actor_id",
                "inbox_url",
                "outbox_url",
                "followers_url",
                "following_url",
            ]
        )
    return actor


def _generate_rsa_keypair() -> tuple[str, str]:
    """Return a freshly generated RSA key pair as PEM strings."""
    key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    private_pem = key.private_bytes(
        encoding=serialization.Encoding.PEM,
        format=serialization.PrivateFormat.PKCS8,
        encryption_algorithm=serialization.NoEncryption(),
    ).decode()
    public_pem = (
        key.public_key()
        .public_bytes(
            encoding=serialization.Encoding.PEM,
            format=serialization.PublicFormat.SubjectPublicKeyInfo,
        )
        .decode()
    )
    return public_pem, private_pem


@transaction.atomic
def ensure_activitypub_identity(
    user, *, rotate_keys: bool = False, expose: bool | None = None
) -> dict[str, bool]:
    """Ensure that ``user`` has a complete ActivityPub identity.

    This function is idempotent and creates missing ``UserProfile`` and
    ``FediActor`` records. URLs are canonicalised and optionally key pairs are
    rotated. Exposure of the ActivityPub endpoints can be toggled via
    ``expose`` or falls back to ``UserProfile.fedi_enabled``.

    Parameters
    ----------
    user:
        The Django ``User`` instance to repair.
    rotate_keys:
        When ``True`` regenerate the actor's RSA key pair.
    expose:
        Optional override for ``fedi_enabled``.

    Returns
    -------
    dict
        Flags describing performed actions.
    """

    flags = {
        "created_profile": False,
        "created_actor": False,
        "rotated_keys": False,
        "exposed": False,
    }

    # Ensure profile exists
    profile, created = UserProfile.objects.get_or_create(user=user)
    flags["created_profile"] = created

    # Determine exposure state
    if expose is None:
        exposed = profile.fedi_enabled
    else:
        exposed = bool(expose)
        if profile.fedi_enabled != exposed:
            profile.fedi_enabled = exposed
            profile.save(update_fields=["fedi_enabled"])
    flags["exposed"] = exposed

    # Ensure actor exists
    try:
        actor = user.fediactor
    except FediActor.DoesNotExist:
        username = user.username
        actor = FediActor.objects.create(
            user=user,
            actor_id=absolute_url(reverse("actor", args=[username])),
            inbox_url=absolute_url(reverse("inbox", args=[username])),
            outbox_url=absolute_url(reverse("outbox", args=[username])),
            followers_url=absolute_url(reverse("followers", args=[username])),
            following_url=absolute_url(reverse("following", args=[username])),
            discoverable=False,
        )
        flags["created_actor"] = True

    # Rotate keys if requested
    if rotate_keys and not flags["created_actor"]:
        public_pem, private_pem = _generate_rsa_keypair()
        actor.public_key_pem = public_pem
        actor.private_key_pem = private_pem
        actor.save(update_fields=["public_key_pem", "private_key_pem"])
        flags["rotated_keys"] = True

    # Canonicalise URLs
    canonicalize_local_actor(actor, save=True)

    # Apply discoverability/exposure
    discoverable = exposed and profile.fedi_discoverable
    if actor.discoverable != discoverable:
        actor.discoverable = discoverable
        actor.save(update_fields=["discoverable"])

    log_evt(
        "activitypub.ensure_identity",
        user=user.username,
        **flags,
    )
    return flags
