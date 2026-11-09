"""Going to get the conversation under a post.

ActivityPub delivers what is addressed to this server and nothing else, so a
post that reached us reached us without its thread: the answers were written on
other servers, to an audience that does not include this one. Nothing is wrong
and nothing is missing — the words were simply never sent here, and a page
saying "no replies" under a post with twenty is saying what it knows rather than
what is true.

The post's own server knows them all, and says where they are. Every object may
carry a ``replies`` collection (ActivityStreams 2.0 §5.3); this server has
served one for its own notes all along, and this is what reads a peer's.
Mastodon added the same thing behind a switch in 4.4 and turned it on in 4.5,
and the shape here is theirs: walked when somebody opens the post, out of band,
with a cooldown so that opening it again asks nothing, and under caps so that
one page view cannot drag in a thousand of somebody else's messages.

What comes back is kept as thread lines and not as posts, which is the one
difference from :mod:`fedi.answers`. That module fetches the post an answer
*hangs from* — a post, which earns a card and a page here. These are answers,
they belong under what they answer, and nobody followed the forty strangers who
wrote them.
"""

from __future__ import annotations

import hashlib
import logging
import time
from collections.abc import Callable
from urllib.parse import urlparse

from django.conf import settings
from django.core.cache import cache

from moviebuff.logs import log_evt

from ..answers import note_in, writer_of
from ..audience import carrying_addressing
from ..models import FediRemoteActivity, FediReply
from ..utils import PeerUnavailable, fetch_ap_object, holds_unstorable_text, normalize_ap_id
from ..utils_remote import is_local_iri
from .collections import collection_items
from .host_budget import authority_of, budget_for
from .readers import asked_as, member_it_is_for
from .replies import keep_answer_in_thread
from .spam import kept_back

logger = logging.getLogger(__name__)

# What one walk may drag in. Mastodon caps a single post at 500 answers and a
# whole tree at 1000; this server is smaller than that by every measure, and the
# point of a ceiling is that opening a post cannot ask another server for a
# thousand things.
MAX_ANSWERS = getattr(settings, "FEDI_THREAD_MAX_ANSWERS", 60)

# How many pages of one collection. A thread long enough to need more than this
# is one a reader opens at its source.
MAX_PAGES = getattr(settings, "FEDI_THREAD_MAX_PAGES", 3)

# How deep. A ``replies`` collection holds the answers to one note and no more —
# ours does, and Mastodon's does — so a conversation is reached a level at a
# time, and the levels have to be bounded like everything else here.
MAX_DEPTH = getattr(settings, "FEDI_THREAD_MAX_DEPTH", 3)

# How long before opening the same post asks its server again. Mastodon waits
# fifteen minutes; so does this. A thread does not change in the time it takes
# somebody to read it, and a post everyone is opening at once must not be a post
# everyone is fetching at once.
COOLDOWN_S = getattr(settings, "FEDI_THREAD_COOLDOWN", 15 * 60)

# How long the page that started a walk goes on asking whether it has come
# back. A walk ends well inside this; one still unfinished past it died with its
# worker, and a page polling for it would poll for nothing.
WALKING_S = 2 * 60
WALKING = "fedi:thread:walking:"

# How long one walk reads, short of the limit a worker is killed at
# (fedi.tasks.POST_READ_TIME_LIMIT) by a read's own bound: killed, it logs nothing and
# leaves its later answers unread on this walk and on the next. What one site can take
# of these is its budget's to say, by the second (fedi.services.host_budget).
WALK_SECONDS = 4 * 60
# How long an address that could not be read is passed over. Nothing else remembers it
# from one walk to the next, and the walk that dies at it dies at it every time.
FAILED_S = 6 * 60 * 60
FAILED = "fedi:thread:failed:"


def ask_for_thread(note_id: str, *, may_walk: Callable[[], bool] | None = None) -> bool:
    """Ask for the conversation under a post, at most once a cooldown.

    Called where a post is drawn on a page of its own. It queues and returns:
    the page shows what this server holds now, and what comes back is there the
    next time — the whole of stale-while-revalidate, and the reason a reader
    never waits on a server that may be down.

    A post of ours is walked too. Its own answers were all addressed here, but
    what somebody said back to one of *those* was addressed to whoever wrote it
    and reached this server only if it happened to. So the page of our own post
    said "two replies" under a conversation of eleven, which is the same
    untruth this module exists to stop telling.

    The cooldown lives in the cache rather than in a row, because that is all it
    has to survive: losing it costs one extra walk.

    ``may_walk`` is asked only when a walk would start, so that reading a post whose
    conversation was asked for a minute ago spends nothing of a visitor's budget; a
    refusal leaves the cooldown as it was, for the next reader to start one.
    """
    note_id = normalize_ap_id(note_id or "")
    if not note_id:
        return False
    cooldown = _key("fedi:thread:", note_id)
    if cache.get(cooldown) is not None or (may_walk is not None and not may_walk()):
        return False
    if not cache.add(cooldown, 1, COOLDOWN_S):
        return False

    from ..tasks import _queue, fetch_thread_task

    # Said before the task is queued, since the task is what unsays it: run
    # inline, it has finished by the time ``_queue`` returns.
    cache.set(_key(WALKING, note_id), 1, WALKING_S)
    _queue(fetch_thread_task, note_id)
    return True


def thread_walking(note_id: str) -> bool:
    """Whether a walk of the conversation under that post is still under way.

    What the page of the post asks, so that answers coming back are drawn as
    they come rather than on the next visit.
    """
    note_id = normalize_ap_id(note_id or "")
    return bool(note_id) and cache.get(_key(WALKING, note_id)) is not None


def thread_walked(note_id: str) -> None:
    """Say the walk under that post is over, however it went."""
    cache.delete(_key(WALKING, normalize_ap_id(note_id or "")))


def _key(prefix: str, note_id: str) -> str:
    return prefix + hashlib.sha1(note_id.encode("utf-8")).hexdigest()


def absorb_thread(note_id: str) -> dict:
    """Walk the conversation under a peer's post and keep what is in it.

    Breadth first, so that the answers to the post itself are read before the
    answers to those — a walk that runs out of budget should have spent it on
    the part of a thread a reader sees first.

    Every address is visited once, however many collections name it: a thread is
    a graph, servers disagree about it, and a loop between two of them would
    otherwise be walked until the budget ran out.

    An answer's server may be down or slow, and what is asked of it comes out of
    a budget of its site's, so what is left for the answers behind it is theirs: past
    that budget an address is passed over for this walk, and ``asked`` counts only what
    went out. Which budget depends on where the walk began: what a post's own site says
    is that site's to pay for, and everything else is named from outside it, however
    many hops on, or a stranger's collection naming one real post would spend what its
    site's own accounts need on all that lies under it.
    """
    note_id = normalize_ap_id(note_id or "")
    read = {"asked": 0, "kept": 0}
    started = _start_from(note_id)
    if not started:
        return read

    # A post for fewer than everyone, and what answers it on its author's own
    # server, is asked for as a member it is for — see fedi.services.readers.
    member, author = _reader_under(note_id)
    seen = {note_id, *(address for address, _collection, _depth in started)}
    queue = [(address, collection, depth, address) for address, collection, depth in started]
    ends = time.monotonic() + WALK_SECONDS
    while queue and read["asked"] < MAX_ANSWERS and time.monotonic() < ends:
        under, collection, depth, began_at = queue.pop(0)
        if not collection or depth > MAX_DEPTH:
            continue
        try:
            entries = _listed_under(
                under, collection, signer=asked_as(member, author, under), named_from=began_at
            )
        except Exception:
            logger.exception("The collection under %.200r could not be read", under)
            continue
        for entry in entries:
            if read["asked"] >= MAX_ANSWERS or time.monotonic() >= ends:
                break
            # Any server taking part can answer anything at its own address, and
            # what stops here would stop every answer queued behind it, on this
            # walk and on each one after: nothing is left to say it was seen.
            try:
                address = _address_of(entry)
                # One of ours needs no fetching, and a post we wrote has its
                # answers here already.
                if not address or address in seen or is_local_iri(address):
                    continue
                seen.add(address)

                known = FediReply.objects.filter(ap_id=address).first()
                if known is not None:
                    # Already here; what answers *it* may not be.
                    queue.append((address, (known.raw or {}).get("replies"), depth + 1, began_at))
                    continue

                if cache.get(_key(FAILED, address)) is not None:
                    continue
                try:
                    answer = _answer_at(
                        address, signer=asked_as(member, author, address), named_from=began_at
                    )
                except PeerUnavailable as exc:
                    if not exc.asked_nothing:
                        read["asked"] += 1
                        cache.set(_key(FAILED, address), 1, FAILED_S)
                    continue
                read["asked"] += 1
                if answer is None:
                    continue
                if _keep(answer, under):
                    read["kept"] += 1
                queue.append((address, answer.get("replies"), depth + 1, began_at))
            except Exception:
                logger.exception("An answer under %.200r could not be read", under)

    log_evt("thread.read", object_id=note_id, **read)
    return read


def _listed_under(under: str, collection, *, signer, named_from: str) -> list:
    """Read what a collection lists, within a budget of the site holding the post.

    Its pages are on that host or are not read, see :func:`~.collections.fetch_page`.
    """
    host = (urlparse(under).hostname or "").lower()
    reads = budget_for(under, named_from)
    if reads.is_held(authority_of(under)):
        return []
    asked_at = time.monotonic()
    try:
        return collection_items(
            collection,
            reference_uri=under,
            max_pages=MAX_PAGES,
            max_items=MAX_ANSWERS,
            signer=signer,
            admit=reads.admitting(host),
        )
    finally:
        reads.charge(host, time.monotonic() - asked_at)


def _start_from(note_id: str) -> list[tuple[str, object, int]]:
    """Return what a walk under that post begins with.

    A peer's post is one address to ask about: its own ``replies``, which came
    with the copy this server holds. Ours has none worth asking about — we
    serve that collection — so the walk starts one level in, at each answer a
    peer sent us, and goes looking for what was said back to those.
    """
    if is_local_iri(note_id):
        held = FediReply.objects.filter(parent_note_id=note_id, deleted_at__isnull=True)
        return [
            (reply.ap_id, (reply.raw or {}).get("replies"), 2)
            for reply in held
            if not is_local_iri(reply.ap_id)
        ]
    post = _held_note(note_id)
    return [(note_id, post.get("replies"), 1)] if post is not None else []


def _held_note(note_id: str) -> dict | None:
    """Return the peer's post this server holds at that address, or ``None``.

    Read off the copy rather than fetched: the walk starts from a post that is
    already on the page somebody just opened, and the address of its collection
    came with it.
    """
    row = _held_row(note_id)
    if row is None:
        return None
    note = (row.payload or {}).get("object")
    return note if isinstance(note, dict) else None


def _held_row(note_id: str):
    return (
        FediRemoteActivity.objects.filter(object_id=note_id, type__in=("Create", "Update"))
        .order_by("-created_at")
        .first()
    )


def _reader_under(note_id: str):
    """Return the member a peer's post is for and its author: who its thread is asked as."""
    row = None if is_local_iri(note_id) else _held_row(note_id)
    if row is None:
        return None, ""
    return member_it_is_for(row.audience, row.remote_actor_id, row.addressees), row.remote_actor_id


def _address_of(entry) -> str:
    """Return the address a collection entry names, written bare or as an object."""
    address = entry.get("id") if isinstance(entry, dict) else entry
    return normalize_ap_id(address) if isinstance(address, str) and address else ""


def _answer_at(address: str, *, signer=None, named_from: str = "") -> dict | None:
    """Fetch one answer, whatever the collection said about it.

    Always fetched, never read out of the collection that named it. A thread
    runs across servers, so a collection can list words written somewhere else,
    and a server is authoritative only for what it serves under its own name. An
    entry arriving with its body filled in is a claim about somebody else's
    post, not a copy of it.

    Raises :class:`PeerUnavailable` when its server could not say, or could not be
    asked.
    """
    document = fetch_ap_object(
        address, signer=signer, raise_unavailable=True, named_from=named_from
    )
    # Taken out of a Create with the Create's addressing, as everywhere a note
    # is: read bare, an answer for followers would be kept as public.
    answer = carrying_addressing(document, note_in(document))
    if answer is None or normalize_ap_id(answer.get("id") or "") != address:
        log_evt("thread.answer.unreadable", object_id=address)
        return None
    return answer


def _keep(answer: dict, under: str) -> bool:
    """File one fetched answer under the note it says it answers."""
    if holds_unstorable_text(answer):
        log_evt("thread.answer.unstorable", object_id=under)
        return False
    if normalize_ap_id(answer.get("inReplyTo") or "") != under:
        # A collection is one server's claim about what answers a note; the
        # answer itself is what says what it answers. Where the two disagree,
        # the answer wins and this one is left where it is.
        log_evt("thread.answer.misfiled", object_id=answer.get("id") or "", parent_note_id=under)
        return False

    author = answer.get("attributedTo")
    if isinstance(author, dict):
        author = author.get("id")
    if not isinstance(author, str) or urlparse(author).hostname != urlparse(answer["id"]).hostname:
        # As everywhere else here: a post is published by the server serving it.
        log_evt("thread.answer.refused", object_id=answer.get("id") or "")
        return False

    if kept_back(author, answer["id"]):
        # Held for the moderators, or turned away by them: the walk is not a
        # way round their decision.
        log_evt("thread.answer.held", object_id=answer["id"])
        return False

    writer = writer_of(author)
    if writer is None:
        return False
    return keep_answer_in_thread(writer, answer) is not None
