"""What every notification test needs: two members, a post, and a peer's delivery."""

import json
from unittest.mock import patch
from uuid import uuid4

from django.contrib.auth import get_user_model
from django.test import RequestFactory

from fedi.models import FediActivity
from fedi.tasks import process_inbox_activity
from fedi.tests.fakes import A_SIGNATURE
from fedi.views import inbox

AP_CT = 'application/ld+json; profile="https://www.w3.org/ns/activitystreams"'
AS2 = "https://www.w3.org/ns/activitystreams"
PUBLIC = f"{AS2}#Public"


def a_member(username, **profile_fields):
    """Return a member with federation on, an identity minted, and ``profile_fields`` set."""
    user = get_user_model().objects.create_user(username=username, password="pwd")
    profile = user.userprofile
    profile.fedi_enabled = True
    for field, value in profile_fields.items():
        setattr(profile, field, value)
    profile.save()
    return user


def note_iri():
    return f"https://example.com/notes/{uuid4()}"


def a_post(
    user,
    *,
    note_id=None,
    title="Dune (2021)",
    content="Watched Dune (2021).",
    visibility="public",
):
    """Publish a note the way a viewing does, for ``visibility``, and return its IRI."""
    note_id = note_id or note_iri()
    activity_id = f"https://example.com/activities/{uuid4()}"
    payload = {
        "@context": [AS2],
        "id": activity_id,
        "type": "Create",
        "actor": user.fediactor.actor_id,
        "to": [PUBLIC] if visibility == "public" else [user.fediactor.followers_url],
        "object": {
            "id": note_id,
            "type": "Note",
            "attributedTo": user.fediactor.actor_id,
            "url": note_id,
            "content": content,
            "tag": [{"type": "Movie", "name": title, "href": "https://example.com/movies/1"}],
            "published": "2026-08-20T10:00:00+00:00",
        },
    }
    FediActivity.objects.create(
        actor=user.fediactor,
        ap_id=activity_id,
        type="Create",
        payload=payload,
        visibility=visibility,
    )
    return note_id


def a_peer(actor_id, username="bob", name="Bob"):
    """Return the actor document a peer's server would serve."""
    return {
        "id": actor_id,
        "type": "Person",
        "preferredUsername": username,
        "name": name,
        "inbox": f"{actor_id}/inbox",
        "outbox": f"{actor_id}/outbox",
        "icon": {"type": "Image", "url": "https://peer.example/avatars/bob.png"},
    }


def deliver(activity, *, to, signed_by):
    """Hand an activity to a member's inbox as a verified delivery.

    The signature is taken as read — what it proves is tested in
    ``fedi/tests`` — but the actor document is the one the branch under test
    reads, so it is the peer's real one.
    """
    request = RequestFactory().post(
        f"/users/{to}/inbox",
        json.dumps(activity),
        content_type=AP_CT,
        HTTP_SIGNATURE=A_SIGNATURE,
    )
    with (
        patch("fedi.tasks.verify_http_signature") as verify,
        patch("fedi.views.process_inbox_activity.delay") as queued,
    ):
        verify.return_value = (signed_by, f"{signed_by['id']}#main-key")
        queued.side_effect = lambda rec_id: process_inbox_activity(rec_id)
        return inbox(request, to)
