"""What this server says one of its accounts is, in the form peers read.

An actor document is fetched by every server that hears of an account, and it
is sent again — whole — each time the account changes (ActivityPub §6.3). Both
are the same document, so it is built here once rather than by the view that
serves it and again by the activity that announces it: a property added to one
and not the other is a profile that reads differently depending on how you
asked for it.
"""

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

# Terms this document uses that the ActivityStreams context does not define. A
# JSON-LD reader expands a document before reading it and drops every term it
# has no definition for, so an undeclared property reaches nobody — which is
# what had been happening to `discoverable`. The names are Mastodon's, because
# they are the ones the rest of the network already knows how to read.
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

# What the document of a member the moderators suspended keeps: enough for a peer
# to know the account, check what it signed, and say it is suspended, as
# Mastodon serves one. Nothing the member wrote about themselves.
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

    Escaped here and not where it is stored: what a member typed is what they
    typed, and this is the one place it becomes markup somebody else renders.
    """
    if not text:
        return ""
    return "<p>" + escape(text).replace("\n", "<br>") + "</p>"


def stand_in_url() -> str:
    """Return the address of the picture a member who chose none goes out with.

    Without one, every server shows its own default, and a member of this one
    looks like an account nobody finished setting up.
    """
    return urljoin(absolute_url("/"), static(MOVIEBUFF_STAND_IN))


def _icon(avatar_url: str) -> dict:
    """Return the ``Image`` an actor's picture travels as."""
    icon = {"type": "Image", "url": avatar_url}
    media_type, _ = mimetypes.guess_type(avatar_url)
    # Only when the address actually says so. A Gravatar URL carries no
    # extension and serves whatever was uploaded, so guessing would put
    # `image/jpeg` on a PNG and hand every reader a wrong answer confidently.
    if media_type:
        icon["mediaType"] = media_type
    return icon


def _attachment(profile) -> list:
    """Return the profile's link as the ``PropertyValue`` row peers show.

    ``rel="me"`` is what lets the site at the other end point back and have the
    pair verified. The label stays in English because this is one document,
    read by servers rather than by the member who is looking at it.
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

    Kept to what :data:`SUSPENDED_KEEPS` names, and saying ``suspended``, while
    the moderators suspend them, or while they are leaving at their own request:
    to a peer, an account on its way out is one to hide all the same.
    """
    from users.models import HIDDEN_RESTRICTIONS, get_or_create_profile

    profile = profile if profile is not None else get_or_create_profile(user)
    actor = actor if actor is not None else user.fediactor
    username = user.username
    actor_url = absolute_url(reverse("actor", args=[username]))
    # Extend AS2 with a MovieBuff namespace and software hint. ActivityStreams
    # 2.0 allows extension terms via JSON-LD contexts.
    namespace = (settings.ACTIVITYPUB_DOMAIN.rstrip("/") or "https://example.com") + "/ns#"

    document = {
        "@context": [
            "https://www.w3.org/ns/activitystreams",
            # Defines publicKey/owner/publicKeyPem; a strict JSON-LD consumer
            # drops those terms (and can't verify our signatures) without it.
            "https://w3id.org/security/v1",
            {"mb": namespace, **EXTENSION_TERMS},
        ],
        "id": actor_url,
        "type": "Person",
        "preferredUsername": username,
        "name": profile.name,
        "summary": summary_html(profile.summary),
        "url": actor_url,
        # The day the account opened, which is what a profile elsewhere prints
        # under the name (AS2 Vocabulary §2.11).
        "published": user.date_joined.isoformat(),
        "inbox": absolute_url(reverse("inbox", args=[username])),
        "outbox": absolute_url(reverse("outbox", args=[username])),
        "followers": absolute_url(reverse("followers", args=[username])),
        "following": absolute_url(reverse("following", args=[username])),
        "discoverable": actor.discoverable,
        # One switch governs both: a member who does not want to be found does
        # not want to be found through a search engine either. Mastodon keeps
        # them apart, so both are stated rather than one left to be inferred.
        "indexable": actor.discoverable,
        # Said either way: a peer that is not told a follow waits for an answer
        # shows it as pending for ever, and one that is not told it does not
        # shows it as done before it is.
        "manuallyApprovesFollowers": profile.approves_followers,
        "endpoints": {"sharedInbox": absolute_url(reverse("shared_inbox"))},
        "publicKey": {
            "id": f"{actor_url}#main-key",
            "owner": actor_url,
            "publicKeyPem": actor.public_key_pem,
        },
        # Non-standard extension to advertise the software name as a fallback.
        "mb:software": "moviebuff",
    }
    if profile.restriction in HIDDEN_RESTRICTIONS:
        return {
            **{name: document[name] for name in SUSPENDED_KEEPS},
            "suspended": True,
        }
    # ActivityStreams 2.0 Vocabulary §2.3 allows Actors to expose an ``icon``
    # image representing the user.
    document["icon"] = _icon(profile.avatar_url or stand_in_url())
    attachment = _attachment(profile)
    # Absent rather than empty: a reader that prints every attachment prints an
    # empty row for an empty list.
    if attachment:
        document["attachment"] = attachment
    return document


def instance_actor_document() -> dict:
    """Return the ``Application`` that stands for this server itself.

    Read by any peer checking a fetch we signed for nobody in particular, so it
    carries what a reader needs to tie the key to a name, and nothing a member
    would: it is nobody's account.
    """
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
