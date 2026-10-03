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

Which is why fetching lives here too. The reference is worth having only when it
says something, so a reply arriving about a post we do not hold sends somebody
to go and get that one post — out of band, once, and never while a page is being
drawn. Read and write in one module because the write exists for the read: the
post is fetched for no other reason than to let the line above a reply name it.
"""

from __future__ import annotations

from urllib.parse import urlparse

from django.urls import reverse

from moviebuff.logs import log_evt

from .cards import local_author, note_movie, remote_author
from .models import FediActivity, FediRemoteActivity, FediRemoteActor, FediReply
from .services.addressing import PUBLIC, account_named, addressed_in
from .services.pieces import tags_in
from .services.tv import is_tv_note, tv_reference
from .utils import fetch_actor, fetch_ap_object, normalize_ap_id
from .utils_remote import is_local_iri

# The verbs that carry a post. A Delete names the same note under the same key
# and is not the post it took down.
CARRIES_A_POST = ("Create", "Update")

# How far up a conversation the post an answer hangs from is looked for. Most
# threads that start from a film are an answer or two deep; a stranger's thread
# is walked this far and no further. See :func:`absorb_answered_note`.
ANCESTORS_MAX = 5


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

    The page is walked twice — once to learn what to look up, once to hand each
    note its answer — so it is held rather than taken as it comes. A caller
    passing a generator, as the page of a peer's posts does, had it emptied by
    the first walk and got an empty mapping back from the second.
    """
    objs = list(objs)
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
    posts = posts_held(
        answers[target].parent_note_id if target in answers else target
        for target in wanted.values()
    )
    return {
        note_id: _reference(obj, target, answers.get(target), posts)
        for obj in objs
        if (note_id := obj.get("id")) and (target := wanted.get(note_id))
    }


def posts_held(note_ids) -> dict[str, dict]:
    """Return what this server holds about each of those posts, by note id.

    ``note`` is the post as its author wrote it, ``author`` how a card names
    them, and ``href`` the page this server opens it on. Read for a whole page
    of notes at once, and shared with whoever else needs to point at a post —
    an answer, for one, has no page of its own and is read at an anchor on the
    page of what it answers.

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
        # The post the conversation hangs from, as its author wrote it: an
        # answer is about whatever that post is about, which is what tells the
        # spoiler guard an answer in a feed talks about an episode.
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


def chase_answered_note(obj: dict, *, height: int = 1) -> bool:
    """Ask for the post a note answers, when this server does not hold it.

    Out of band, always. This is called where a note is stored — inside a task
    on the inbox path, inside an outbox walk on the other — and neither is a
    place to dial another server and wait for it.

    Asked every time the post is still missing rather than only the first time
    the reply is stored: a reply that arrived before this server could fetch
    what it answers would otherwise stay contextless for good, and the check
    above costs nothing once the post is in.

    ``height`` is how far above the answer that came in the post asked for sits:
    1 for the post it answers, 2 for the one that post answers, and so on.
    """
    target = answered_id(obj)
    # One of ours would already be here, and a post nobody can be sure of is
    # not worth a request: see :func:`absorb_answered_note`.
    if not target or is_local_iri(target) or held(target):
        return False

    from .tasks import _queue, fetch_answered_note_task

    _queue(fetch_answered_note_task, target, height)
    return True


def absorb_answered_note(note_id: str, height: int = 1) -> bool:
    """Fetch the post a reply answers and keep it, so the reply can name it.

    Kept the way any other peer's post is, under the account that wrote it, so
    that it has a page here to open, a title read off it, and a card of its own
    when a reader goes looking. Nothing about it is special except why it is
    here.

    And up the conversation from there, a post at a time, for as long as none
    of them is about a film or a series: an answer belongs in the feed of every
    server when the conversation it is part of started from one, and that is
    only learnt at the top (see :mod:`fedi.services.topic`). The walk stops at
    the first post that is, at the top of the thread, at a post this server
    already holds, and in any case ``ANCESTORS_MAX`` posts up — past that it is
    somebody else's server paying for a conversation of unknown depth, and a
    film that far up is no longer what the answer is about.
    """
    note_id = normalize_ap_id(note_id or "")
    if not note_id or is_local_iri(note_id) or held(note_id):
        return False

    note = note_in(fetch_ap_object(note_id))
    if note is None or normalize_ap_id(note.get("id") or "") != note_id:
        # A document that is not the post we asked for. A walk to it stays on
        # the host it was asked of, so this is that server answering for
        # something else rather than another one answering in its place.
        log_evt("answer.post.unreadable", object_id=note_id)
        return False

    author = note.get("attributedTo")
    if isinstance(author, dict):
        author = author.get("id")
    if not isinstance(author, str) or urlparse(author).hostname != urlparse(note_id).hostname:
        # A post is published by the server that serves it. Anything else is a
        # note claiming to have been written somewhere it was not.
        log_evt("answer.post.refused", object_id=note_id)
        return False

    if writer_of(author) is None:
        return False

    from .services.remote_sync import record_remote_activity

    row = record_remote_activity(author, note, chase_answers=False)
    log_evt("answer.post.stored", object_id=note_id, remote_actor=author, stored=row is not None)
    if row is not None and not row.about_a_title and height < ANCESTORS_MAX:
        chase_answered_note(note, height=height + 1)
    return row is not None


def note_in(document) -> dict | None:
    """Return the Note a fetched document is, or the one it carries.

    Shared with :mod:`fedi.services.threads`, which walks the other direction:
    what a server answers with is the same shape whether we asked for the post
    above an answer or the answers below a post.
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

    A thread is mostly strangers, so this is reached for accounts nobody here
    follows. It keeps a profile and nothing else: knowing who wrote the words
    under a post is not following them.
    """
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
    # A page has to print something under an avatar, and an account that names
    # itself nothing is still reachable by its handle.
    defaults["display_name"] = defaults["display_name"] or defaults["username"]
    writer, _ = FediRemoteActor.objects.update_or_create(id=actor_id, defaults=defaults)
    return writer
