"""The post a reply answers, so a card can say what it is answering.

A reply read on its own says nothing. "OUI !" is a card a reader cannot place:
no title, no grade, no day — the words and a face, in a column of posts about
films. ActivityPub gives every reply the address of what it answers in
``inReplyTo``, and this reads that address back into the few things a card
prints above the byline: who was answered, what the conversation was about, and
where the post is read.

How much of that there is depends on whether this server holds the post. One it
holds is named outright — its author as the card names any author, its title as
the note spells it, and a page here to open. One it has never seen leaves only
what the reply itself carries: the account it names in a ``Mention``, which is
also the account it addresses, and the address it answers. That is enough for a
line saying who was answered and where the conversation is, and not enough for
a title.
"""

from __future__ import annotations

from urllib.parse import urlparse

from django.urls import reverse

from .cards import local_author, note_movie, remote_author
from .models import FediActivity, FediRemoteActivity, FediReply
from .services.addressing import PUBLIC, account_named, addressed_in
from .services.pieces import tags_in
from .services.tv import is_tv_note, tv_reference
from .utils import normalize_ap_id
from .utils_remote import is_local_iri

# The verbs that carry a post. A Delete names the same note under the same key
# and is not the post it took down.
CARRIES_A_POST = ("Create", "Update")


def answered_id(obj: dict) -> str:
    """Return the address of the post a note answers, or "" when it answers none."""
    value = obj.get("inReplyTo")
    if isinstance(value, dict):
        value = value.get("id")
    return normalize_ap_id(value) if isinstance(value, str) and value else ""


def note_title(obj: dict) -> str:
    """Return the title a note names in its ``tag``, film or show alike.

    The name the note itself spells, not one looked up: a reference is one line
    above a card, and resolving a subject to write it would cost a query per
    post on the page for a handful of words the note is already carrying.
    """
    if is_tv_note(obj):
        return tv_reference(obj)[1]
    return note_movie(obj)[0]


def answering(objs) -> dict[str, dict]:
    """Return, per note, the post it answers — for the line a card prints.

    Notes that answer nothing are simply absent, so a caller reads the answer
    for a note out of the mapping and gets nothing for a post.

    Read for a whole page at once. Every post in a feed could be a reply, and a
    reference resolved a post at a time would be four queries per card.
    """
    wanted = {
        note_id: target
        for obj in objs
        if (note_id := obj.get("id")) and (target := answered_id(obj))
    }
    if not wanted:
        return {}

    # An answer to an answer: the account that was answered is the one who wrote
    # the answer above, and the post the whole thread hangs from is theirs.
    answers = {
        reply.ap_id: reply
        for reply in FediReply.objects.filter(
            ap_id__in=set(wanted.values()), deleted_at__isnull=True
        )
    }
    posts = _posts_held(
        answers[target].parent_note_id if target in answers else target
        for target in wanted.values()
    )
    return {
        note_id: _reference(obj, target, answers.get(target), posts)
        for obj in objs
        if (note_id := obj.get("id")) and (target := wanted.get(note_id))
    }


def _posts_held(note_ids) -> dict[str, dict]:
    """Return what this server holds about each of those posts, by note id.

    Both tables, peers' first and ours second: a post of ours is one we are sure
    of, and a peer's row claiming the same address — which the host check on the
    way in already makes impossible — would not be allowed to stand for it.

    Oldest first in each, so that an edit stored beside the post it supersedes
    is the one left in the mapping.
    """
    note_ids = {note_id for note_id in note_ids if note_id}
    if not note_ids:
        return {}

    held: dict[str, dict] = {}
    for row in (
        FediRemoteActivity.objects.filter(object_id__in=note_ids, type__in=CARRIES_A_POST)
        .order_by("created_at")
        .values(
            "id",
            "object_id",
            "payload",
            "remote_actor__id",
            "remote_actor__username",
            "remote_actor__display_name",
            "remote_actor__avatar_url",
        )
    ):
        held[row["object_id"]] = {
            "note": (row["payload"] or {}).get("object") or {},
            "author": remote_author(
                row["remote_actor__id"],
                row["remote_actor__username"],
                display_name=row["remote_actor__display_name"] or "",
                avatar=row["remote_actor__avatar_url"] or "",
            ),
            # A peer's post is read on the page this server minted for it.
            "href": reverse("remote_note", args=[row["id"]]),
        }
    for row in (
        FediActivity.objects.filter(
            object_id__in=note_ids, type__in=CARRIES_A_POST, deleted_at__isnull=True
        )
        .order_by("created_at")
        .values(
            "object_id",
            "payload",
            "actor__user__username",
            "actor__user__userprofile__display_name",
            "actor__user__userprofile__avatar_url",
        )
    ):
        held[row["object_id"]] = {
            "note": (row["payload"] or {}).get("object") or {},
            "author": local_author(
                row["actor__user__username"],
                display_name=row["actor__user__userprofile__display_name"] or "",
                avatar=row["actor__user__userprofile__avatar_url"] or "",
            ),
            # A post of ours is at home under its own address.
            "href": row["object_id"],
        }
    return held


def _reference(obj: dict, target: str, answer, posts: dict) -> dict:
    """Return what a card prints above a reply: who was answered, and where."""
    post = posts.get(answer.parent_note_id if answer else target)
    if answer is not None:
        author = _answer_author(answer)
        # Straight to the words that were answered rather than to the top of a
        # thread the reader would then have to search.
        anchor = f"#reply-{answer.id}"
    else:
        author = post["author"] if post else _named_by(obj)
        anchor = ""
    return {
        "author": author,
        # Only where the post is held: a title is what a note says it is about,
        # and a note this server has never seen says nothing.
        "title": note_title(post["note"]) if post else "",
        "href": f"{post['href']}{anchor}" if post else _elsewhere(target),
        # What is left when there is neither: the reader still learns that the
        # conversation is happening, and on which server.
        "host": urlparse(target).hostname or "",
    }


def _answer_author(answer) -> dict:
    """How a card names whoever wrote the answer that was answered."""
    if is_local_iri(answer.author_actor_id):
        return local_author(
            answer.author_username,
            display_name=answer.author_display_name,
            avatar=answer.author_avatar_url,
        )
    return remote_author(
        answer.author_actor_id,
        answer.author_username,
        display_name=answer.author_display_name,
        avatar=answer.author_avatar_url,
    )


def _named_by(obj: dict) -> dict:
    """Who a reply says it is answering, read off the reply and nothing else.

    A reply names whoever it answers in a ``Mention`` and addresses them in
    ``to`` — that pair is what makes an answer a notification anywhere on the
    Fediverse — so a post this server has never seen still has a name attached
    to it. Nothing is dereferenced and nothing is looked up: this runs while a
    page is being drawn.
    """
    named = {
        tag["href"]: tag.get("name")
        for tag in tags_in(obj)
        if tag.get("type") == "Mention" and isinstance(tag.get("href"), str)
    }
    for address in addressed_in(obj):
        handle = named.get(address)
        if address in PUBLIC or not isinstance(handle, str) or not handle:
            continue
        # ``@name@host``, which is the one spelling every server writes here.
        username = handle.lstrip("@").split("@")[0]
        here = account_named(address)
        return local_author(here) if here else remote_author(address, username)
    return {}


def _elsewhere(target: str) -> str:
    """The post's own address, for a conversation this server does not hold."""
    return target if urlparse(target).scheme == "https" else ""
