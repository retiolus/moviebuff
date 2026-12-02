"""The post a reply answers, so a card can say what it is answering.

Read from ``inReplyTo``; a post never seen is fetched out of band, never while a page is drawn.
"""

from __future__ import annotations

import hashlib
from collections.abc import Iterable
from urllib.parse import urlparse

from django.contrib.auth.base_user import AbstractBaseUser
from django.contrib.auth.models import AnonymousUser
from django.core.cache import cache

from moviebuff.logs import log_evt
from moviebuff.throttle import within_budget

from .audience import PUBLIC_AUDIENCE
from .cards import local_author, note_movie, remote_author
from .models import FediActivity, FediRemoteActivity, FediRemoteActor, FediReply, server_of
from .selectors import posts_held
from .services.addressing import PUBLIC, account_named, addressed_in
from .services.domains import is_suspended
from .services.host_budget import site_at
from .services.pieces import content_warning, list_envelope_in, list_name, tags_in
from .services.tv import is_tv_note, tv_reference
from .utils import PeerUnavailable, address_in, fetch_actor, fetch_ap_object, normalize_ap_id
from .utils_actor import actor_of
from .utils_remote import is_local_iri

# The verbs that carry a post; a Delete names the same note but is not the post.
CARRIES_A_POST = ("Create", "Update")

# How far up a thread the post an answer hangs from is looked for (``absorb_answered_note``).
ANCESTORS_MAX = 5

# How long a post asked for is not asked for again, and how many one site's answers may ask for.
CHASED_S = 60 * 60
CHASED_PER_SITE = 60


def answered_id(obj: dict) -> str:
    """Return the address of the post a note answers, or "" when it answers none."""
    value = obj.get("inReplyTo")
    if isinstance(value, dict):
        value = value.get("id")
    return address_in(value)


def note_title(obj: dict) -> str:
    """Return the title a note names in its ``tag``, film or show alike, or the list it carries.

    The note's own spelling, not looked up: a lookup would cost a query per post on the page.
    """
    envelope = list_envelope_in(obj)
    if envelope:
        # A list's name is its author's words, covered by any warning they put over it.
        return "" if content_warning(obj) else list_name(envelope)
    if is_tv_note(obj):
        return tv_reference(obj)[1]
    return note_movie(obj)[0]


def answering(
    objs: Iterable[dict], *, reader: AbstractBaseUser | AnonymousUser | None
) -> dict[str, dict]:
    """Return, per note, the post it answers, for the line a card prints.

    Held, not a generator: the page is walked twice. A post ``reader`` may not read is not held.
    """
    objs = list(objs)
    wanted = {
        note_id: target
        for obj in objs
        if (note_id := obj.get("id")) and (target := answered_id(obj))
    }
    if not wanted:
        return {}

    # An answer to an answer: the answered account wrote the answer above; the thread hangs from
    # their post.
    answers = {
        reply.ap_id: reply
        for reply in FediReply.objects.readable_by(actor_of(reader)).filter(
            ap_id__in=set(wanted.values()), deleted_at__isnull=True
        )
    }
    posts = posts_held(
        (
            answers[target].parent_note_id if target in answers else target
            for target in wanted.values()
        ),
        reader=reader,
    )
    signed_in = bool(getattr(reader, "is_authenticated", False))
    return {
        note_id: _reference(obj, target, answers.get(target), posts, signed_in=signed_in)
        for obj in objs
        if (note_id := obj.get("id")) and (target := wanted.get(note_id))
    }


def _reference(obj: dict, target: str, answer, posts: dict, *, signed_in: bool) -> dict:
    """Return what a card prints above a reply: who was answered, and where."""
    post = posts.get(answer.parent_note_id if answer else target)
    # A page anybody may open may be indexed: a post kept out of search lends the line no title.
    titled = post and (signed_in or post["visibility"] == PUBLIC_AUDIENCE)
    if answer is not None:
        author = _answer_author(answer)
        # Straight to the words answered, not the top of a thread.
        anchor = f"#reply-{answer.id}"
    else:
        author = post["author"] if post else _named_by(obj)
        anchor = ""
    return {
        "author": author,
        # Only where the post is held: a note never seen says nothing of its title.
        "title": note_title(post["note"]) if titled else "",
        "href": f"{post['href']}{anchor}" if post else _elsewhere(target),
        # With neither, the reader still learns the conversation exists, and on which server.
        "host": urlparse(target).hostname or "",
        # The post the thread hangs from: an answer is about what it is about, which feeds the
        # spoiler guard.
        "note": post["note"] if post else {},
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

    A ``Mention`` plus ``to`` makes a notification anywhere; nothing is dereferenced while drawing.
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
        username = handle.lstrip("@").split("@")[0]
        here = account_named(address)
        return local_author(here) if here else remote_author(address, username)
    return {}


def _elsewhere(target: str) -> str:
    """The post's own address, for a conversation this server does not hold."""
    return target if urlparse(target).scheme == "https" else ""


def held(note_id: str) -> bool:
    """Whether this server already has the post at that address, anywhere."""
    if not note_id:
        return False
    return (
        FediRemoteActivity.objects.filter(object_id=note_id, type__in=CARRIES_A_POST).exists()
        or FediActivity.objects.filter(
            object_id=note_id, type__in=CARRIES_A_POST, deleted_at__isnull=True
        ).exists()
        or FediReply.objects.filter(ap_id=note_id, deleted_at__isnull=True).exists()
    )


def chase_answered_note(obj: dict, *, height: int = 1, named_from: str = "") -> bool:
    """Queue a fetch of the post a note answers if not held; ``height`` is how far above it sits.

    At most hourly and within a site's share: an outbox page holds thousands of notes.
    """
    target = answered_id(obj)
    named_from = named_from or address_in(obj.get("id"))
    # One of ours would already be here; a post nobody can be sure of is not worth a request.
    if not target or is_local_iri(target) or held(target) or not _may_chase(named_from, target):
        return False

    from .tasks import _queue, fetch_answered_note_task

    _queue(fetch_answered_note_task, target, height, named_from)
    return True


def _may_chase(named_from: str, target: str) -> bool:
    """Whether a worker may go after that post: not lately, and within its sender's share."""
    key = "fedi:chased:" + hashlib.sha1(target.encode()).hexdigest()
    if cache.get(key) is not None:
        return False
    if not within_budget("fedi:chased", site_at(named_from), CHASED_PER_SITE, window=CHASED_S):
        log_evt("answer.post.not_chased", object_id=target)
        return False
    return cache.add(key, 1, CHASED_S)


def absorb_answered_note(
    note_id: str, height: int = 1, named_from: str = "", *, opened: bool = False
) -> bool:
    """Fetch the post a reply answers and keep it, so the reply can name it.

    Walks up until a post is about a film or series, at most ``ANCESTORS_MAX`` posts.
    """
    note_id = normalize_ap_id(note_id or "")
    if not note_id or is_local_iri(note_id) or held(note_id):
        return False

    try:
        document = fetch_ap_object(note_id, raise_unavailable=True, named_from=named_from)
    except PeerUnavailable as exc:
        log_evt("answer.post.put_off", object_id=note_id, reason=str(exc))
        return False
    return keep_fetched_note(note_id, document, height=height, named_from=named_from, opened=opened)


def keep_fetched_note(
    note_id: str, document, *, height: int = 1, named_from: str = "", opened: bool = False
) -> bool:
    """Keep the post ``document`` is, read at ``note_id``, when it is that post and its author's.

    ``opened`` by a member: kept for them alone, on no other page, its thread not walked.
    """
    note = note_in(document)
    # One held stays as it was: a member's opening it must not change it for everybody.
    if held(note_id):
        return False
    if note is None or address_in(note.get("id")) != note_id or is_local_iri(note_id):
        # A document that is not the post asked for: that server answered for something else.
        log_evt("answer.post.unreadable", object_id=note_id)
        return False

    author = note.get("attributedTo")
    if isinstance(author, dict):
        author = author.get("id")
    if not isinstance(author, str) or server_of(author) != server_of(note_id):
        # A post is published by the server that serves it; anything else claims to be written
        # elsewhere.
        log_evt("answer.post.refused", object_id=note_id)
        return False

    writer = writer_of(author)
    if writer is None:
        return False

    from .services.remote_sync import keep_opened, record_remote_activity

    if opened:
        kept = keep_opened(writer, note) is not None
        log_evt("answer.post.opened", object_id=note_id, remote_actor=author, stored=kept)
        return kept
    row = record_remote_activity(author, note, chase_answers=False)
    log_evt("answer.post.stored", object_id=note_id, remote_actor=author, stored=row is not None)
    if row is not None and not row.about_a_title and height < ANCESTORS_MAX:
        chase_answered_note(note, height=height + 1, named_from=named_from or note_id)
    return row is not None


def note_in(document) -> dict | None:
    """Return the Note a fetched document is, or the one it carries.

    Shared with :mod:`fedi.services.threads`: a server answers in the same shape either way.
    """
    if not isinstance(document, dict):
        return None
    if document.get("type") == "Note":
        return document
    obj = document.get("object")
    if document.get("type") in CARRIES_A_POST and isinstance(obj, dict):
        return obj if obj.get("type") == "Note" else None
    return None


def writer_of(actor_id: str):
    """The row for whoever wrote a post, fetched once if this server lacks one.

    Keeps a profile only (not a follow); none for a suspended account.
    """
    if is_suspended(actor_id):
        log_evt("answer.post.writer.suspended", remote_actor=actor_id)
        return None
    known = FediRemoteActor.objects.filter(id=actor_id).first()
    if known is not None:
        return known

    from .services.remote_sync import actor_defaults

    try:
        document = fetch_actor(actor_id)
    except Exception as exc:
        log_evt("answer.post.writer.failed", remote_actor=actor_id, error_message=str(exc))
        return None
    defaults = actor_defaults(actor_id, document)
    # A page must print something under an avatar; the handle will do.
    defaults["display_name"] = defaults["display_name"] or defaults["username"]
    writer, _ = FediRemoteActor.objects.update_or_create(id=actor_id, defaults=defaults)
    return writer
