"""Write the post a list is published in, and the documents its address serves.

A list goes out the way NeoDB federates a collection: an ordinary ``Note``, which
any server shows as a post, carrying among its pieces a ``Shelf`` that holds the
list itself — its name, what it is for, and its titles as ``ShelfItem``s, or
the address of their pages. A
catalogue keeps a copy of the list from that envelope and follows its edits; a
server that knows nothing of catalogues shows the name, the description and a
link.

The lists app owns the rows and hands this module plain values
(:class:`ListHeader`, :class:`ListedWork`): the wire format is built here, and
nothing here reads a list.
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
from fedi.services.notes import note_collections, stands_in_place, withdraw_note
from fedi.services.pieces import SHELF_ITEM_TYPE, SHELF_TYPE
from fedi.utils import AP_CONTEXT, absolute_url, ap_actor, ap_time, enqueue_fanout, wire_body

# Below the 50 KiB over which Takahē, and so NeoDB, refuses an inbox body
# (JSONLD_MAX_SIZE), with room to spare.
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
    """Return the address of the post a list is published in."""
    return absolute_url(reverse("note_object", args=[note_uuid]))


def paragraphs(text: str) -> str:
    """Plain text as HTML paragraphs, a blank line between two, a line break kept."""
    paras = [p.strip("\n") for p in re.split(r"\n{2,}", text) if p.strip()]
    return "".join(f"<p>{escape(p).replace(chr(10), '<br>')}</p>" for p in paras)


def list_content(header: ListHeader, *, described: bool = True) -> str:
    """Return the text a server that knows nothing of lists shows: name, description, link.

    Nothing in it depends on the titles. An add, a removal or a move then sends
    an ``Update`` whose text is unchanged, which Mastodon records as no edit and
    tells no booster about; a rename or a new description is an edit, and shows
    as one.
    """
    parts = [f"<p><strong>{escape(header.title)}</strong></p>"]
    if described and header.description:
        parts.append(paragraphs(header.description))
    parts.append(f'<p><a href="{escape(header.url)}">{escape(header.url)}</a></p>')
    return "".join(parts)


def shelf_item(work: ListedWork) -> dict:
    """Return one title as NeoDB writes a member of a collection (``ap_member_entry``).

    No id and no position: the order of the array is the order of the list.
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

    Never a ``shelfType``: NeoDB routes a ``Shelf`` carrying one to the shelves
    every account has (watched, wished for…), and one without it to collections.
    ``updated`` is always there, because NeoDB keeps or drops its copy by it.
    """
    shelf = {
        "id": header.url,
        "type": SHELF_TYPE,
        "name": header.title,
        "content": header.description,
        # NeoDB renders a collection's brief as Markdown whatever it is told; it is
        # written here as typed, and plain text reads as Markdown save a few marks.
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
        # An empty array, never a missing one: it is what tells NeoDB to empty
        # its copy (fetch_remote_list_members).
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
    """Return page ``page`` of a list's titles, ``works`` being the titles on it.

    Shaped as NeoDB's own pages (``ap_items_page``): ``prev`` and ``next`` only
    while they name a page that exists, so a page past the end links nowhere.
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

    Nobody mirrors a list from it — the envelope inside the post is what is
    read — so it takes the one shape that never grows.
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
    # Dated by the list, never by the write: a list's post is filed where the list
    # was made, here and on Mastodon, so no change brings it back to the top.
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
    note.update(note_collections(note_uuid))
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

    The Note's ``updated`` is what Mastodon, on a post it fetches, and Takahē, on
    every ``Update``, show as an edit; the titles moving the envelope's clock is
    not one. ``written`` is the Note the post carries now, if known.
    """
    if not isinstance(written, dict) or written.get("content") != content:
        return ap_time(header.updated_at)
    stamp = written.get("updated")
    return stamp if isinstance(stamp, str) else None


def _fits(activity: dict) -> bool:
    return len(wire_body(activity)) <= INLINE_BUDGET_BYTES


# The fewest bytes one title takes inline. A list with more titles than the
# budget holds of these cannot travel inline, and is not serialised to find out.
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

    By reference, as NeoDB sends its own collections, so that each of its reads
    walks the titles as they stand: NeoDB retries a read it could not finish
    with the titles it was first handed, and an inline copy would bring back,
    minutes later, what a change since took off. Only a followers-only list
    goes inline, within the budget, because NeoDB reads pages as its own
    server, which no list kept for followers answers.

    Whether the text carries the description is settled first, on the widest
    activity this title and description could ever travel in — by reference,
    edited, to the widest audience, with the most titles a list could declare.
    So it never changes because the titles did, nor between a ``Create`` and the
    ``Update``s after it: a text that changed would be an edit on Mastodon. When
    the description is too heavy for both copies, the text leaves it out and the
    envelope keeps it whole.

    ``written`` is the Note an ``Update`` replaces: while the text is the same,
    the Note keeps the ``updated`` it had, or still has none.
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

    ``activity`` and ``note_uuid`` are the post the list stands in now, if any:
    it is edited in place while it stands for the same readers, and otherwise
    withdrawn and written anew at a new address, never one used before.
    ``announce`` makes a record's first edit news (see :mod:`fedi.backfill`).
    Atomic on its own, because it writes up to three times.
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
    activity_id = absolute_url(reverse("activity", args=[uuid4()]))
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
        )
        # A list's post stands where the list was made, so no page brings it back
        # up. ``created_at`` is auto_now_add, which ignores a value given to create.
        FediActivity.objects.filter(pk=act.pk).update(created_at=header.created_at)
        act.created_at = header.created_at
    else:
        act = activity
        act.ap_id = activity_id
        act.type = verb
        act.payload = payload
        if announce:
            act.backfilled = False
        act.save(update_fields=["ap_id", "type", "payload", "backfilled", "updated_at"])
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
