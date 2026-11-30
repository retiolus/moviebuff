"""The actor document peers read, built once for both the view and the ``Update`` activity."""

from __future__ import annotations

import mimetypes
from urllib.parse import urljoin

from django.conf import settings
from django.templatetags.static import static
from django.urls import reverse
from django.utils.html import escape

from fedi.models import FediInstanceActor
from fedi.utils import absolute_url
from moviebuff.avatars import MOVIEBUFF_STAND_IN

# Terms outside the ActivityStreams context: a JSON-LD reader drops undeclared ones (Mastodon's
# names).
EXTENSION_TERMS = {
    "toot": "http://joinmastodon.org/ns#",
    "schema": "http://schema.org#",
    "PropertyValue": "schema:PropertyValue",
    "value": "schema:value",
    "discoverable": "toot:discoverable",
    "indexable": "toot:indexable",
    "manuallyApprovesFollowers": "as:manuallyApprovesFollowers",
    "suspended": "toot:suspended",
}

# What a suspended member's document keeps, as Mastodon serves one: nothing the member wrote.
SUSPENDED_KEEPS = (
    "@context",
    "id",
    "type",
    "preferredUsername",
    "inbox",
    "outbox",
    "followers",
    "following",
    "publicKey",
)


def summary_html(text: str) -> str:
    """Return a member's own words as the HTML an AS2 ``summary`` carries.

    Escaped here, the one place stored text becomes markup for others.
    """
    if not text:
        return ""
    return "<p>" + escape(text).replace("\n", "<br>") + "</p>"


def stand_in_url() -> str:
    """Return the address of the picture a member who chose none goes out with."""
    return urljoin(absolute_url("/"), static(MOVIEBUFF_STAND_IN))


def _icon(avatar_url: str) -> dict:
    """Return the ``Image`` an actor's picture travels as."""
    icon = {"type": "Image", "url": avatar_url}
    media_type, _ = mimetypes.guess_type(avatar_url)
    # Only when the address says so: a Gravatar URL has no extension and may serve a PNG as
    # `image/jpeg`.
    if media_type:
        icon["mediaType"] = media_type
    return icon


def _attachment(profile) -> list:
    """Return the profile's link as the ``PropertyValue`` row peers show.

    ``rel="me"`` lets the linked site verify the pair; the label stays English, read by servers.
    """
    if not profile.website:
        return []
    href = escape(profile.website)
    return [
        {
            "type": "PropertyValue",
            "name": "Website",
            "value": f'<a href="{href}" rel="me nofollow noopener">{href}</a>',
        }
    ]


def actor_document(user, *, profile=None, actor=None) -> dict:
    """Return the ActivityStreams ``Person`` that stands for ``user``.

    Reduced to :data:`SUSPENDED_KEEPS` and ``suspended`` while suspended or leaving.
    """
    from users.models import HIDDEN_RESTRICTIONS, get_or_create_profile

    profile = profile if profile is not None else get_or_create_profile(user)
    actor = actor if actor is not None else user.fediactor
    username = user.username
    actor_url = absolute_url(reverse("actor", args=[username]))
    namespace = (settings.ACTIVITYPUB_DOMAIN.rstrip("/") or "https://example.com") + "/ns#"

    document = {
        "@context": [
            "https://www.w3.org/ns/activitystreams",
            # Defines publicKey/owner/publicKeyPem; a strict JSON-LD consumer drops them without it.
            "https://w3id.org/security/v1",
            {"mb": namespace, **EXTENSION_TERMS},
        ],
        "id": actor_url,
        "type": "Person",
        "preferredUsername": username,
        "name": profile.name,
        "summary": summary_html(profile.summary),
        "url": actor_url,
        "published": user.date_joined.isoformat(),
        "inbox": absolute_url(reverse("inbox", args=[username])),
        "outbox": absolute_url(reverse("outbox", args=[username])),
        "followers": absolute_url(reverse("followers", args=[username])),
        "following": absolute_url(reverse("following", args=[username])),
        "discoverable": actor.discoverable,
        # One switch governs both; Mastodon keeps them apart, so both are stated.
        "indexable": actor.discoverable,
        # Always said: a peer not told shows a follow as pending for ever.
        "manuallyApprovesFollowers": profile.approves_followers,
        "endpoints": {"sharedInbox": absolute_url(reverse("shared_inbox"))},
        "publicKey": {
            "id": f"{actor_url}#main-key",
            "owner": actor_url,
            "publicKeyPem": actor.public_key_pem,
        },
        "mb:software": "moviebuff",
    }
    if profile.restriction in HIDDEN_RESTRICTIONS:
        return {
            **{name: document[name] for name in SUSPENDED_KEEPS},
            "suspended": True,
        }
    document["icon"] = _icon(profile.avatar_url or stand_in_url())
    attachment = _attachment(profile)
    # Absent rather than empty: a reader prints an empty row for an empty list.
    if attachment:
        document["attachment"] = attachment
    return document


def instance_actor_document() -> dict:
    """Return the ``Application`` that stands for this server itself."""
    actor = FediInstanceActor.current()
    shared_inbox = absolute_url(reverse("shared_inbox"))
    return {
        "@context": [
            "https://www.w3.org/ns/activitystreams",
            "https://w3id.org/security/v1",
            {"manuallyApprovesFollowers": EXTENSION_TERMS["manuallyApprovesFollowers"]},
        ],
        "id": actor.actor_id,
        "type": "Application",
        "preferredUsername": FediInstanceActor.username(),
        "name": FediInstanceActor.username(),
        "inbox": shared_inbox,
        "outbox": absolute_url(reverse("instance_actor_outbox")),
        "endpoints": {"sharedInbox": shared_inbox},
        "manuallyApprovesFollowers": True,
        "publicKey": {
            "id": f"{actor.actor_id}#main-key",
            "owner": actor.actor_id,
            "publicKeyPem": actor.public_key_pem,
        },
    }
