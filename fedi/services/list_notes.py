"""Write the post a list is published in, and the documents its address serves.

A list goes out as NeoDB federates a collection: a ``Note`` carrying a ``Shelf``.
"""

from __future__ import annotations

import re
from collections.abc import Sequence
from dataclasses import dataclass, replace
from datetime import datetime
from uuid import UUID, uuid4

from django.conf import settings
from django.contrib.auth.base_user import AbstractBaseUser
from django.db import transaction
from django.urls import reverse
from django.utils.html import escape

from fedi.audience import Visibility, addressed_as
from fedi.models import FediActivity
from fedi.services.domains import published_as
from fedi.services.note_collections import note_collections
from fedi.services.notes import stands_in_place, withdraw_note
from fedi.services.pieces import SHELF_ITEM_TYPE, SHELF_TYPE
from fedi.utils import (
    AP_CONTEXT,
    absolute_url,
    ap_actor,
    ap_time,
    enqueue_fanout,
    update_id,
    wire_body,
)

# Below the 50 KiB over which Takahē, and so NeoDB, refuses an inbox body (JSONLD_MAX_SIZE),
# with room to spare.
INLINE_BUDGET_BYTES = 40 * 1024
# NeoDB's AP_PAGE_SIZE: a page of titles holds what one of its own pages holds.
ITEMS_PAGE_SIZE = 100
# The widest totalItems a list could ever declare.
WIDEST_TOTAL = 2**31 - 1

CREATE = "Create"
UPDATE = "Update"


@dataclass(frozen=True)
class ListedWork:
    """One title on a list, as it travels."""

    url: str  # the work's catalogue address: the id movie_ap_object / tv_ap_object serve
    note: str  # plain text, "" when none


@dataclass(frozen=True)
class ListHeader:
    """What a list says about itself, as it travels."""

    url: str  # the list page, which is the envelope's id and href
    items_url: str  # the list's titles, as an OrderedCollection
    title: str
    description: str  # newlines normalised and stripped, at most the description cap
    visibility: str  # one of fedi.audience.Visibility's values
    created_at: datetime
    updated_at: datetime  # when what the list says last changed


def note_url(note_uuid: UUID) -> str:
    return absolute_url(reverse("note_object", args=[note_uuid]))


def _paragraphs(text: str) -> str:
    paras = [p.strip("\n") for p in re.split(r"\n{2,}", text) if p.strip()]
    return "".join(f"<p>{escape(p).replace(chr(10), '<br>')}</p>" for p in paras)


def list_content(header: ListHeader, *, described: bool = True) -> str:
    """Return the text a server that knows nothing of lists shows: name, description, link.

    Independent of the titles: Mastodon records an unchanged ``Update`` text as no edit.
    """
    parts = [f"<p><strong>{escape(header.title)}</strong></p>"]
    if described and header.description:
        parts.append(_paragraphs(header.description))
    parts.append(f'<p><a href="{escape(header.url)}">{escape(header.url)}</a></p>')
    return "".join(parts)


def shelf_item(work: ListedWork) -> dict:
    """Return one title as NeoDB writes a member of a collection (``ap_member_entry``).

    No id and no position: array order is list order.
    """
    item = {"type": SHELF_ITEM_TYPE, "withRegardTo": work.url}
    if work.note:
        item["commentText"] = work.note
    return item


def last_page(total: int) -> int:
    """Return the number of the last page of a list's titles; an empty list has one."""
    return max(1, -(-total // ITEMS_PAGE_SIZE))


def _page_url(header: ListHeader, page: int) -> str:
    return f"{header.items_url}?page={page}"


def envelope(
    header: ListHeader, *, author: str, total: int, works: Sequence[ListedWork] | None
) -> dict:
    """Return the ``Shelf`` a list travels as; ``works=None`` names its titles by reference.

    Never a ``shelfType`` (NeoDB routes those to account shelves); ``updated`` is always set.
    """
    shelf = {
        "id": header.url,
        "type": SHELF_TYPE,
        "name": header.title,
        "content": header.description,
        # NeoDB renders a collection's brief as Markdown whatever it is told; it is written
        # here as typed, and plain text reads as Markdown save a few marks.
        "mediaType": "text/plain",
        "published": ap_time(header.created_at),
        "updated": ap_time(header.updated_at),
        "attributedTo": author,
        "href": header.url,
        "totalItems": total,
    }
    if works is None:
        shelf["first"] = _page_url(header, 1)
        shelf["last"] = _page_url(header, last_page(total))
    else:
        # An empty array, never a missing one: it is what tells NeoDB to empty its copy
        # (fetch_remote_list_members).
        shelf["orderedItems"] = [shelf_item(work) for work in works]
    return shelf


def items_collection(header: ListHeader, *, total: int) -> dict:
    """Return the collection of a list's titles, which names its first and last page."""
    return {
        "@context": AP_CONTEXT,
        "id": header.items_url,
        "type": "OrderedCollection",
        "totalItems": total,
        "first": _page_url(header, 1),
        "last": _page_url(header, last_page(total)),
    }


def items_page(header: ListHeader, *, total: int, page: int, works: Sequence[ListedWork]) -> dict:
    """Return page ``page`` of a list's titles, shaped as NeoDB's (``ap_items_page``).

    ``prev`` and ``next`` appear only for pages that exist.
    """
    last = last_page(total)
    doc = {
        "@context": AP_CONTEXT,
        "id": _page_url(header, page),
        "type": "OrderedCollectionPage",
        "partOf": header.items_url,
        "orderedItems": [shelf_item(work) for work in works],
    }
    if 1 < page <= last:
        doc["prev"] = _page_url(header, page - 1)
    if 1 <= page < last:
        doc["next"] = _page_url(header, page + 1)
    return doc


def list_document(header: ListHeader, *, author: str, total: int) -> dict:
    """Return what a list's address answers a peer: its envelope, always by reference.

    Nobody mirrors a list from it, so it takes the one shape that never grows.
    """
    return {"@context": AP_CONTEXT, **envelope(header, author=author, total=total, works=None)}


def _payload(
    header: ListHeader,
    *,
    verb: str,
    visibility: str,
    author: str,
    followers_url: str,
    note_uuid: UUID,
    activity_id: str,
    total: int,
    works: Sequence[ListedWork] | None,
    described: bool,
    written: dict | None,
) -> dict:
    note_id = note_url(note_uuid)
    addressing = addressed_as(visibility, followers_url)
    content = list_content(header, described=described)
    text_edited = _text_edited(header, content, written) if verb == UPDATE else None
    # Dated by the list, never by the write: a list's post is filed where the list was made,
    # here and on Mastodon, so no change brings it back to the top.
    published = ap_time(header.created_at)
    note = {
        "id": note_id,
        "type": "Note",
        "attributedTo": author,
        "url": note_id,
        **addressing,
        "content": content,
        "published": published,
    }
    if text_edited:
        note["updated"] = text_edited
    note.update(note_collections(note_uuid, note, new=written is None))
    note["relatedWith"] = [envelope(header, author=author, total=total, works=works)]
    activity = {
        "@context": AP_CONTEXT,
        "id": activity_id,
        "type": verb,
        "actor": author,
        **addressing,
        "object": note,
        "published": published,
    }
    if text_edited:
        activity["updated"] = text_edited
    return activity


def _text_edited(header: ListHeader, content: str, written: dict | None) -> str | None:
    """Return when the post's text last changed, ``None`` while it never has.

    Mastodon and Takahē show the Note's ``updated`` as an edit: titles must not move it.
    """
    if not isinstance(written, dict) or written.get("content") != content:
        return ap_time(header.updated_at)
    stamp = written.get("updated")
    return stamp if isinstance(stamp, str) else None


def _fits(activity: dict) -> bool:
    return len(wire_body(activity)) <= INLINE_BUDGET_BYTES


# The fewest bytes one title takes inline. A list with more titles than the budget holds of
# these cannot travel inline, and is not serialised to find out.
_LEAST_ITEM_BYTES = len(wire_body(shelf_item(ListedWork(url="", note=""))))


def list_activity(
    header: ListHeader,
    *,
    verb: str,
    author: str,
    followers_url: str,
    note_uuid: UUID,
    activity_id: str,
    works: Sequence[ListedWork],
    written: dict | None = None,
) -> dict:
    """Return the activity a list is published in, its titles by reference or inline.

    Inline only for followers-only lists: NeoDB retries by reference with its first titles.
    """
    shape = {
        "author": author,
        "followers_url": followers_url,
        "note_uuid": note_uuid,
        "activity_id": activity_id,
    }
    widest = _payload(
        header,
        verb=UPDATE,
        visibility=Visibility.PUBLIC,
        total=WIDEST_TOTAL,
        works=None,
        described=True,
        written=None,
        **shape,
    )
    described = _fits(widest)
    total = len(works)
    if (
        header.visibility == Visibility.FOLLOWERS
        and total * _LEAST_ITEM_BYTES <= INLINE_BUDGET_BYTES
    ):
        inline = _payload(
            header,
            verb=verb,
            visibility=header.visibility,
            total=total,
            works=works,
            described=described,
            written=written,
            **shape,
        )
        if _fits(inline):
            return inline
    return _payload(
        header,
        verb=verb,
        visibility=header.visibility,
        total=total,
        works=None,
        described=described,
        written=written,
        **shape,
    )


@transaction.atomic
def write_list_note(
    *,
    owner: AbstractBaseUser,
    header: ListHeader,
    works: Sequence[ListedWork],
    activity: FediActivity | None,
    note_uuid: UUID | None,
    announce: bool,
) -> tuple[FediActivity, UUID]:
    """Write the post a list is published in, and send it to whoever it is for.

    Edited in place for the same readers, else withdrawn and rewritten at a new address.
    """
    actor = owner.fediactor
    profile = owner.userprofile
    if activity is not None and not stands_in_place(activity, actor, header.visibility):
        if activity.deleted_at is None:
            withdraw_list_note(owner=owner, activity=activity, note_uuid=note_uuid)
        activity = None
    if activity is None:
        note_uuid = uuid4()
    chosen = header.visibility
    # Addressed as it was published while it stands, as an entry's note is
    # (:func:`fedi.services.notes.note_visibility`).
    header = replace(
        header,
        visibility=published_as(actor, chosen) if activity is None else activity.visibility,
    )
    verb = CREATE if activity is None else UPDATE
    activity_id = (
        absolute_url(reverse("activity", args=[uuid4()]))
        if activity is None
        else update_id(note_url(note_uuid))
    )
    payload = list_activity(
        header,
        verb=verb,
        author=ap_actor(actor),
        followers_url=actor.followers_url,
        note_uuid=note_uuid,
        activity_id=activity_id,
        works=works,
        written=None if activity is None else activity.payload.get("object"),
    )
    if activity is None:
        act = FediActivity.objects.create(
            actor=actor,
            ap_id=activity_id,
            type=verb,
            payload=payload,
            visibility=header.visibility,
            narrowed_by_limit=header.visibility != chosen,
            backfilled=not announce,
        )
        # A list's post stands where the list was made, so no page brings it back up.
        # ``created_at`` is auto_now_add, which ignores a value given to create.
        FediActivity.objects.filter(pk=act.pk).update(created_at=header.created_at)
        act.created_at = header.created_at
    else:
        act = activity
        act.type = verb
        act.payload = payload
        if announce:
            act.backfilled = False
        act.save(update_fields=["type", "payload", "backfilled", "updated_at"])
    if settings.ACTIVITYPUB_ENABLED and profile.fedi_enabled:
        transaction.on_commit(lambda: enqueue_fanout(act))
    return act, note_uuid


def withdraw_list_note(
    *, owner: AbstractBaseUser, activity: FediActivity, note_uuid: UUID | None
) -> None:
    """Withdraw the post a list is published in, from whoever it was for and who reacted."""
    if note_uuid is None:
        return
    withdraw_note(owner, activity, note_url(note_uuid))
