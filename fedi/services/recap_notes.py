"""A recap shared as a ``Note``: the member's words, a link, and the pictures they picked."""

from __future__ import annotations

from dataclasses import dataclass
from uuid import UUID, uuid4

from django.contrib.auth.base_user import AbstractBaseUser
from django.db import transaction
from django.utils import timezone
from django.utils.html import escape

from fedi.audience import addressed_as
from fedi.models import FediActivity
from fedi.services.domains import published_as
from fedi.services.list_notes import paragraphs
from fedi.services.note_collections import note_collections
from fedi.services.notes import withdraw_note
from fedi.services.recap_pieces import IMAGE_TYPE, RECAP_FIELD
from fedi.utils import (
    AP_CONTEXT,
    ap_actor,
    ap_time,
    fan_out_after_commit,
    may_deliver,
    new_activity_id,
    note_address,
    update_id,
)

CREATE = "Create"
UPDATE = "Update"


@dataclass(frozen=True)
class Picture:
    """A picture a post carries: where it is served, what it shows in words, and its size."""

    url: str
    description: str
    width: int
    height: int


def recap_content(text: str, link: str) -> str:
    """The member's words, then the link on a line of its own."""
    return f'{paragraphs(text)}<p><a href="{escape(link)}">{escape(link)}</a></p>'


def attachment(picture: Picture) -> dict:
    return {
        "type": IMAGE_TYPE,
        "mediaType": "image/png",
        "url": picture.url,
        "name": picture.description,
        "width": picture.width,
        "height": picture.height,
    }


def standing_posts(owner: AbstractBaseUser, year: int):
    """The posts of ``owner``'s recap of ``year`` still up, the latest first."""
    return FediActivity.objects.filter(
        actor__user=owner,
        type__in=(CREATE, UPDATE),
        deleted_at__isnull=True,
        **{f"payload__object__{RECAP_FIELD}__year": year},
    ).order_by("-created_at")


def withdraw_recap_posts(owner: AbstractBaseUser, year: int, *, keep: int | None = None) -> None:
    """Take down the posts of ``owner``'s recap of ``year``, all but the one ``keep`` names."""
    for act in standing_posts(owner, year).exclude(pk=keep):
        withdraw_note(owner, act, act.payload["object"]["id"])


@transaction.atomic
def write_recap_note(
    *,
    owner: AbstractBaseUser,
    text: str,
    link: str,
    year: int,
    visibility: str,
    pictures: tuple[Picture, ...] = (),
) -> FediActivity:
    """Post the recap to whoever ``visibility`` names, editing its post still up for them."""
    actor = owner.fediactor
    shown = published_as(actor, visibility)
    edited = standing_posts(owner, year).filter(visibility=shown).first()
    withdraw_recap_posts(owner, year, keep=edited.pk if edited else None)
    now = ap_time(timezone.now())
    if edited is None:
        note_uuid = uuid4()
        activity_id = new_activity_id()
        published = now
    else:
        written = edited.payload["object"]
        note_uuid = UUID(written["id"].rstrip("/").rsplit("/", 1)[-1])
        activity_id = update_id(written["id"])
        published = written["published"]
    note_id = note_address(note_uuid)
    addressing = addressed_as(shown, actor.followers_url)
    author = ap_actor(actor)
    note = {
        "id": note_id,
        "type": "Note",
        "attributedTo": author,
        "url": note_id,
        **addressing,
        "content": recap_content(text, link),
        "published": published,
        RECAP_FIELD: {"year": year, "href": link},
        **({"attachment": [attachment(each) for each in pictures]} if pictures else {}),
        **note_collections(note_uuid, addressing, new=edited is None),
    }
    # Mastodon takes an Update without ``updated`` for a poll's refresh, and drops the edit.
    stamp = {} if edited is None else {"updated": now}
    note.update(stamp)
    payload = {
        "@context": AP_CONTEXT,
        "id": activity_id,
        "type": CREATE if edited is None else UPDATE,
        "actor": author,
        **addressing,
        "object": note,
        "published": published,
        **stamp,
    }
    if edited is None:
        act = FediActivity.objects.create(
            actor=actor,
            ap_id=activity_id,
            type=CREATE,
            payload=payload,
            visibility=shown,
            narrowed_by_limit=shown != visibility,
        )
    else:
        act = edited
        act.type = UPDATE
        act.payload = payload
        act.save(update_fields=["type", "payload", "updated_at"])
    if may_deliver(owner):
        fan_out_after_commit(act)
    return act
