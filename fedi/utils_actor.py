"""Helpers for managing local ActivityPub actors."""

from __future__ import annotations

from django.contrib.auth.base_user import AbstractBaseUser
from django.contrib.auth.models import AnonymousUser
from django.core.exceptions import ImproperlyConfigured
from django.db import transaction
from django.urls import reverse

from moviebuff.logs import log_evt
from users.models import UserProfile

from .models import FediActor, new_key_pair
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


@transaction.atomic
def ensure_activitypub_identity(
    user, *, rotate_keys: bool = False, expose: bool | None = None
) -> dict[str, bool]:
    """Ensure ``user`` has a complete ActivityPub identity, idempotently; return what was done."""

    flags = {
        "created_profile": False,
        "created_actor": False,
        "rotated_keys": False,
        "exposed": False,
    }

    profile, created = UserProfile.objects.get_or_create(user=user)
    flags["created_profile"] = created

    if expose is None:
        exposed = profile.fedi_enabled
    else:
        exposed = bool(expose)
        if profile.fedi_enabled != exposed:
            profile.fedi_enabled = exposed
            profile.save(update_fields=["fedi_enabled"])
    flags["exposed"] = exposed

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

    if rotate_keys and not flags["created_actor"]:
        public_pem, private_pem = new_key_pair()
        actor.public_key_pem = public_pem
        actor.private_key_pem = private_pem
        actor.save(update_fields=["public_key_pem", "private_key_pem"])
        flags["rotated_keys"] = True

    canonicalize_local_actor(actor, save=True)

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
