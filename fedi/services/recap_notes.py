"""The post a member writes to share their recap of a year: words and a link.

A plain ``Note`` that every server reads, with nothing of the catalogue in it:
the link is what a reader opens, and its preview is what a server draws.
"""

from __future__ import annotations

from uuid import uuid4

from django.conf import settings
from django.contrib.auth.base_user import AbstractBaseUser
from django.db import transaction
from django.urls import reverse
from django.utils import timezone
from django.utils.html import escape

from fedi.audience import addressed_as
from fedi.models import FediActivity
from fedi.services.domains import published_as
from fedi.services.list_notes import paragraphs
from fedi.services.notes import note_collections
from fedi.utils import AP_CONTEXT, absolute_url, ap_actor, ap_time, enqueue_fanout

CREATE = "Create"


def recap_content(text: str, link: str) -> str:
    """The member's words, then the link on a line of its own."""
    return f'{paragraphs(text)}<p><a href="{escape(link)}">{escape(link)}</a></p>'


@transaction.atomic
def write_recap_note(
    *, owner: AbstractBaseUser, text: str, link: str, visibility: str
) -> FediActivity:
    """Write the post and send it to whoever ``visibility`` names."""
    actor = owner.fediactor
    shown = published_as(actor, visibility)
    note_uuid = uuid4()
    note_id = absolute_url(reverse("note_object", args=[note_uuid]))
    activity_id = absolute_url(reverse("activity", args=[uuid4()]))
    addressing = addressed_as(shown, actor.followers_url)
    published = ap_time(timezone.now())
    author = ap_actor(actor)
    note = {
        "id": note_id,
        "type": "Note",
        "attributedTo": author,
        "url": note_id,
        **addressing,
        "content": recap_content(text, link),
        "published": published,
        **note_collections(note_uuid),
    }
    act = FediActivity.objects.create(
        actor=actor,
        ap_id=activity_id,
        type=CREATE,
        payload={
            "@context": AP_CONTEXT,
            "id": activity_id,
            "type": CREATE,
            "actor": author,
            **addressing,
            "object": note,
            "published": published,
        },
        visibility=shown,
        narrowed_by_limit=shown != visibility,
    )
    if settings.ACTIVITYPUB_ENABLED and owner.userprofile.fedi_enabled:
        transaction.on_commit(lambda: enqueue_fanout(act))
    return act
