"""Pull a followed account's own posts so its profile is not blank.

ActivityPub delivers what an account publishes *after* you follow it. Everything
it published before is only reachable by reading its outbox, which is what this
module does once a follow is accepted. Mastodon deliberately skips this step;
for a movie log an empty profile is useless, so MovieBuff reads the outbox, but
bounded and only from a server whose posts it can actually interpret.
"""

from __future__ import annotations

import hashlib
import logging
import time
from datetime import timedelta
from typing import NamedTuple
from urllib.parse import urlparse

from django.core.cache import cache
from django.db import DataError, InterfaceError, OperationalError, transaction
from django.utils import timezone

from fedi.audience import PUBLIC, addressed, carrying_addressing, delivered_to
from fedi.models import FediRemoteActivity, FediRemoteActor, FediReply
from fedi.services.collections import collection_pages
from fedi.services.domains import is_suspended
from fedi.services.host_budget import HOST_BUDGET, site_at
from fedi.services.movies import (
    TITLE_UNANSWERED,
    ensure_movie_from_note,
    forget_remote_review,
    upsert_remote_review,
)
from fedi.services.pieces import catalogue_tag, list_envelope_in
from fedi.services.remote_lists import (
    SUPERSEDED,
    UNCHANGED,
    absorb_list_note,
    forget_remote_list,
    keep_carrier,
)
from fedi.services.replies import keep_answer_in_thread
from fedi.services.topic import spread_to_answers
from fedi.services.tv import (
    ensure_subject_from_note,
    forget_remote_tv_review,
    level_of,
    show_of,
    upsert_remote_tv_review,
)
from fedi.utils import (
    actor_spellings,
    address_in,
    fetch_actor,
    holds_unstorable_text,
    is_catalogue_actor,
    is_moviebuff_actor,
    normalize_ap_id,
    sanitize_remote_html,
    written_by,
)
from fedi.utils_remote import account_name, display_name_in, peer_link
from moviebuff.logs import log_evt
from moviebuff.throttle import within_budget

logger = logging.getLogger(__name__)

# Verbs that carry a Note we can show. Anything else is another server's
# business and is left alone.
STORED_TYPES = ("Create", "Update")

SYNC_TTL_HOURS = 6

# What one run reads. A catch-up is the common case — a handful of pages off the
# top, abandoned as soon as one holds nothing new — while a history read is the
# once-per-account cost of learning what an account did before this server had
# heard of it, and is taken a stretch at a time until it runs out.
CATCHUP_MAX_PAGES = 5
HISTORY_MAX_PAGES = 40
# Of one page. NeoDB's hold 100, and a megabyte holds thousands: what a stretch is
# stopped by comes between pages, so one page is what it cannot be stopped inside.
PAGE_NOTES_MAX = 200

# How long one run reads before it stops itself, between two pages. Short of the
# limit a worker is killed at (fedi.tasks.OUTBOX_STRETCH_TIME_LIMIT) by room for a
# slow page and its notes, because a run killed there asks for no next one: that
# account's history would wait six hours and then for somebody to open its page.
STRETCH_SECONDS = 7 * 60
# How long the run after one that took all that time waits. Longer than a host's
# budget takes to refill, since what a slow server is held to is the share it gets.
AFTER_A_LONG_STRETCH_SECONDS = 30 * 60

# Longer than the retries of a held entry add up to, so that reading a note again
# while it waits sets off no second chain beside the first.
HELD_ENTRY_SECONDS = 2 * 60 * 60
# How many of those one site's notes may set off in that time: a page of an outbox
# holds thousands of notes, and every one is otherwise nine reads and a place in a
# worker's queue. The site holding the document they name has its budgets for that,
# and a share of its own here would be a stranger's to spend.
HELD_ENTRIES_PER_SITE = 20


def actor_defaults(actor_id: str, data: dict, *, probe_software: bool = True) -> dict:
    """Return the profile fields worth keeping for any remote actor.

    ``probe_software`` off leaves out what the server runs, for a caller
    updating an actor already on file: which software a server runs does not
    change because somebody edited their name, and finding out costs a request
    to its nodeinfo. The two questions asked of it read one document — see
    :func:`fedi.utils.nodeinfo_of_host` — so asking both costs one request.
    """
    from fedi.services.profiles import icon_url

    url = data.get("url")
    if isinstance(url, list):
        url = next((u for u in url if isinstance(u, str)), "")
    if isinstance(url, dict):
        url = url.get("href", "")
    fallback_name = urlparse(actor_id).path.rsplit("/", 1)[-1]
    defaults = {
        "username": account_name(data, otherwise=fallback_name),
        "display_name": display_name_in(data),
        "avatar_url": icon_url(data),
        "summary": sanitize_remote_html(data.get("summary") or ""),
        "profile_url": peer_link(url),
        "host": urlparse(actor_id).hostname or "",
        "approves_followers": data.get("manuallyApprovesFollowers") is True,
    }
    if probe_software:
        defaults["is_moviebuff"] = is_moviebuff_actor(actor_id, data)
        defaults["is_catalogue"] = is_catalogue_actor(actor_id, data)
    return defaults


def _note_of(activity) -> tuple[str, dict] | None:
    """Return ``(ap_id, activity)`` when the entry carries a usable Note."""
    if not isinstance(activity, dict):
        # A bare IRI would cost one fetch each. The inbox brings the object
        # along next time the account posts, so it is not worth the traffic.
        return None
    ap_id = activity.get("id")
    if not isinstance(ap_id, str):
        return None
    if activity.get("type") == "Note":
        # An outbox is meant to hold the activities that raised the posts, and
        # NeoDB's holds the posts themselves. What we came for is the post, so
        # it is wrapped in the activity that would have carried it rather than
        # skipped for arriving without one.
        return ap_id, {"type": "Create", "id": ap_id, "object": activity}
    obj = activity.get("object")
    if not isinstance(obj, dict):
        return None
    if activity.get("type") not in STORED_TYPES or obj.get("type") != "Note":
        return None
    return ap_id, activity


def _theirs_to_store(actor_id: str, host: str, ap_id: str, payload: dict) -> bool:
    """Whether a peer's activity may be kept under their name at all."""
    if is_suspended(actor_id):
        log_evt("remote.record.refused", remote_actor=actor_id, reason="suspended")
        return False
    # An outbox is not a licence to publish under someone else's name.
    if not host or not peer_link(ap_id) or urlparse(ap_id).hostname != host:
        return False
    if holds_unstorable_text(payload):
        log_evt("remote.record.refused", remote_actor=actor_id, ap_id=ap_id, reason="unstorable")
        return False
    if not written_by(actor_id, payload.get("object")):
        log_evt("remote.record.not_theirs", remote_actor=actor_id, ap_id=ap_id)
        return False
    return True


def _store(
    remote_actor: FediRemoteActor,
    ap_id: str,
    payload: dict,
    *,
    chase_answers=True,
    left: list | None = None,
) -> bool:
    """Upsert one remote activity. Returns whether it was new.

    ``chase_answers`` off for a post fetched *because* something answered it —
    that post is the context, and going after its own would walk up a
    conversation of unknown depth at another server's expense.

    ``left`` is a walk's, which can read a note again: it collects the notes whose
    filing nobody is left to wait on, and a note already waited on is not read, or
    a document failing for good would stop every note after it on each pass.
    """
    if not _theirs_to_store(remote_actor.id, remote_actor.host, ap_id, payload):
        return False
    if not _for_us(remote_actor, payload.get("object")):
        return False
    obj = carrying_addressing(payload, payload.get("object"))
    # A list is kept with the post that carries it or not at all: one whose post
    # the database refuses would be carried by none, and nothing would let it go.
    with transaction.atomic():
        kept_list = None
        if isinstance(obj, dict) and remote_actor.publishes_entries:
            if list_envelope_in(obj):
                kept_list = absorb_list_note(remote_actor, payload)
                if kept_list == SUPERSEDED:
                    return False
            elif payload.get("type") == "Update":
                # The post stopped carrying a list.
                forget_remote_list(remote_actor.id, obj.get("id") or "")
        if kept_list is None:
            activity, created = FediRemoteActivity.objects.update_or_create(
                ap_id=ap_id,
                defaults={
                    "remote_actor": remote_actor,
                    "type": payload.get("type", "Create"),
                    "payload": payload,
                },
            )
        else:
            activity, created = keep_carrier(
                remote_actor, ap_id, payload, None if kept_list == UNCHANGED else kept_list
            )
            if activity is None:
                return False
    # Filed against the subject here and now, while the payload is at hand: the
    # pages that show it must not resolve a subject, let alone fetch one, inline.
    # Each filer reads the note alone, so the note is addressed as its post is.
    if isinstance(obj, dict):
        if left is None or not _held_entry_waits(activity):
            try:
                file_entry(remote_actor, obj)
            except TITLE_UNANSWERED:
                if not _file_once_answered(activity) and left is not None:
                    left.append(ap_id)
        file_under_title(activity, obj)
        if chase_answers:
            # Imported here because what fetches a post a reply answers is what
            # stores one, so naming it up top would close the circle.
            from fedi.answers import chase_answered_note

            chase_answered_note(obj, named_from=remote_actor.id)
        # An answer is a post in the feed and a line in a thread under what it
        # answers. It is both, and this is where the second one is written.
        keep_answer_in_thread(remote_actor, obj)
    return created


def file_entry(remote_actor: FediRemoteActor, obj: dict, *, allow_fetch: bool = True) -> bool:
    """File a note under the title it is about, and say whether it came to an entry.

    A note is a film entry or a TV entry, and each filer leaves the other's alone.
    Raises one of :data:`TITLE_UNANSWERED` when the title waits on a TMDB or a server
    that could not answer, once both filers have had their say.
    """
    filed = False
    unanswered = None
    for filer in (upsert_remote_review, upsert_remote_tv_review):
        try:
            filed = filer(remote_actor, obj, allow_fetch=allow_fetch) is not None or filed
        except TITLE_UNANSWERED as exc:
            unanswered = exc
    if unanswered is not None:
        raise unanswered
    return filed


def _file_once_answered(activity: FediRemoteActivity) -> bool:
    """Ask a worker to file an entry whose title nobody could answer for yet.

    Only the filing is tried again: the post is kept, and whoever it told was told.
    Says whether a worker has it: one may be at it already, and past its sender's
    site's share none is asked, which leaves the entry to its next edit, a later walk of the page
    or ``backfill_remote_reviews --fetch``.
    """
    from fedi.tasks import file_held_entry_task, queue_with_backoff

    remote_actor_id, note_id = activity.remote_actor_id, activity.object_id
    if not cache.add(_held_entry_key(remote_actor_id, note_id), 1, HELD_ENTRY_SECONDS):
        return True
    if not within_budget(
        "fedi:held-entries",
        site_at(remote_actor_id),
        HELD_ENTRIES_PER_SITE,
        window=HELD_ENTRY_SECONDS,
    ):
        held_entry_settled(remote_actor_id, note_id)
        log_evt("remote.entry.not_held", remote_actor=remote_actor_id, note_id=note_id)
        return False
    transaction.on_commit(
        lambda: queue_with_backoff(file_held_entry_task, remote_actor_id, note_id)
    )
    return True


def _held_entry_waits(activity: FediRemoteActivity) -> bool:
    key = _held_entry_key(activity.remote_actor_id, activity.object_id)
    return cache.get(key) is not None


def _held_entry_key(remote_actor_id: str, note_id: str) -> str:
    named = f"{remote_actor_id} {note_id}".encode()
    return "fedi:held-entry:" + hashlib.sha1(named).hexdigest()


def held_entry_settled(remote_actor_id: str, note_id: str) -> None:
    """Say no worker is at that note's filing any more, so a later read may ask one."""
    cache.delete(_held_entry_key(remote_actor_id, note_id))


def file_held_entry(remote_actor_id: str, note_id: str) -> bool:
    """File against its title the entry this server holds for a peer's note.

    Read off the last version stored, as a page reads it: an edit kept since
    the filing failed is the entry now. Raises one of :data:`TITLE_UNANSWERED`
    while nobody can answer for the title yet.
    """
    if is_suspended(remote_actor_id):
        return False
    activity = (
        FediRemoteActivity.objects.filter(
            remote_actor_id=remote_actor_id, object_id=note_id, type__in=STORED_TYPES
        )
        .select_related("remote_actor")
        .order_by("-id")
        .first()
    )
    if activity is None:
        return False
    obj = carrying_addressing(activity.payload, activity.payload.get("object"))
    if not isinstance(obj, dict):
        return False
    filed = file_entry(activity.remote_actor, obj)
    file_under_title(activity, obj)
    return filed


def _for_us(remote_actor: FediRemoteActor, obj) -> bool:
    """Whether a peer's post is one this server has anywhere to put.

    A sibling's are, all of them: it holds what this one holds, and its posts
    read here the way they read there. A catalogue holds more kinds of work
    than this one does — books, records, games — and an entry about one of those
    is not something this server can file, show or ever act on. Such an account
    still reads as an account here: what it watched is on its page, and the
    rest stays where it belongs. A catalogue's list is ours too: of its titles,
    the films and series are kept, and the rest counted.
    """
    if not isinstance(obj, dict):
        return False
    if remote_actor.is_moviebuff or not remote_actor.is_catalogue:
        return True
    return bool(catalogue_tag(obj)) or bool(list_envelope_in(obj))


def file_under_title(activity, obj: dict) -> None:
    """Point an entry at a title that did not exist when the entry was stored.

    Storing it looked the title up and found nothing, because the two filers
    above are what bring in a title this server has never seen — and they run
    after. So this runs after them, and only for the entries still unfiled.
    """
    if activity.movie_id or activity.show_id:
        return
    movie = ensure_movie_from_note(obj, allow_fetch=False)
    show = None
    if movie is None:
        subject = ensure_subject_from_note(obj)
        show = show_of(subject, level_of(subject)) if subject is not None else None
    if movie is None and show is None:
        return
    FediRemoteActivity.objects.filter(pk=activity.pk).update(
        movie=movie, show=show, about_a_title=True
    )
    if not activity.about_a_title:
        spread_to_answers(activity.object_id)


class _Read(NamedTuple):
    """What one stretch of an outbox came to."""

    pages: int
    seen: int
    stored: int
    cursor: str
    # Whether the walk ran out of things this server did not have, rather than
    # out of budget. A walk that stopped on its budget has more above what it
    # read, and saying so is what reopens the history below it.
    caught_up: bool
    # Seconds until its host has room, when its budget stopped the stretch.
    wait: float | None = None
    # Whether it stopped at its deadline with more to read.
    out_of_time: bool = False
    # Whether the last page read with notes on it ended on one this server did not have,
    # so that what lies under it may be new as well, or left a note to read again.
    above_known: bool = False


def _read_stretch(
    remote_actor: FediRemoteActor,
    outbox: str,
    *,
    max_pages: int,
    start_url: str = "",
    stop_when_known: bool = False,
    remember=None,
    deadline: float | None = None,
) -> _Read:
    """Store the notes a stretch of an outbox holds, and say where it stopped.

    ``stop_when_known`` ends the walk at the first page whose every note this
    server already had, which is what makes looking at a profile cost one page
    once its history has been read. A page carrying no note we can read is not
    that page: it says nothing about whether there is anything new below it.

    ``remember`` is told where the walk has got to after every page, so that a
    run which never reaches its end has still left somewhere to carry on from.

    A page with a note whose title could not be asked about, and nobody left to wait
    on it, is where the stretch stops, to be read again once there is room: going
    past it would lose that entry, and an account with thousands of titles new to
    this server asks for more of them at once than any host's budget holds.

    ``deadline``, on the monotonic clock, is checked between pages, so that the place
    kept is the start of one.
    """
    pages = seen = stored = 0
    cursor = ""
    caught_up = False
    stopped_on_a_page = False
    out_of_time = False
    saw_notes = knew_some = False
    reading = start_url
    # Every request and the time its answer takes, from the budget every other read
    # of that host draws on.
    host = (urlparse(outbox).hostname or "").lower()
    admit = HOST_BUDGET.admitting(host)
    asked_at = time.monotonic()
    for entries, following in collection_pages(
        outbox,
        reference_uri=remote_actor.id,
        max_pages=max_pages,
        start_url=start_url,
        admit=admit,
    ):
        HOST_BUDGET.charge(host, time.monotonic() - asked_at)
        pages += 1
        seen += len(entries)
        notes = [n for n in (_note_of(entry) for entry in entries) if n is not None]
        if stop_when_known and notes:
            saw_notes = True
            # Asked before they are stored, after which every one of them is known. An id
            # no database takes is _store's to refuse, one note at a time: in this question
            # it would end the walk. Only the last note can say the new ones end here: one
            # further up may be known out of order, from a delivery, a chase or a run killed
            # partway down this page.
            knew_some = FediRemoteActivity.objects.filter(
                ap_id__in=[
                    ap_id
                    for ap_id, _payload in notes[:PAGE_NOTES_MAX]
                    if not holds_unstorable_text(ap_id)
                ][-1:]
            ).exists()
        elif stop_when_known:
            # A walk only goes on from a page with something new on it, so the known note
            # that page ended on was not where the new ones end.
            knew_some = False
        left = []
        fresh = sum(_stored(remote_actor, *note, left=left) for note in notes[:PAGE_NOTES_MAX])
        stored += fresh
        if left:
            cursor, stopped_on_a_page = reading, True
            break
        cursor = reading = following
        if remember is not None:
            remember(following)
        if stop_when_known and notes and not fresh:
            caught_up = True
            break
        if deadline is not None and following and time.monotonic() >= deadline:
            out_of_time = True
            break
        asked_at = time.monotonic()
    else:
        # The page that ended the walk by failing took its time too.
        HOST_BUDGET.charge(host, time.monotonic() - asked_at)
    # Nowhere left to go is caught up too, and is how a short outbox ends.
    caught_up = (caught_up or not cursor) and not stopped_on_a_page
    return _Read(
        pages,
        seen,
        stored,
        cursor,
        caught_up,
        HOST_BUDGET.window if stopped_on_a_page else admit.wait,
        out_of_time,
        saw_notes and (not knew_some or stopped_on_a_page),
    )


def _stored(remote_actor: FediRemoteActor, ap_id: str, payload: dict, *, left: list) -> bool:
    """Store one note of an outbox; whatever becomes of it holds up none after it.

    Filing runs once the row is committed, so a note that cannot be filed stays
    kept: what draws it has to cope with it either way.
    """
    try:
        return _store(remote_actor, ap_id, payload, left=left)
    except (DataError, UnicodeEncodeError) as exc:
        log_evt(
            "remote.record.refused",
            remote_actor=remote_actor.id,
            ap_id=ap_id,
            reason="data",
            error=str(exc),
        )
        return False
    except (OperationalError, InterfaceError):
        # The database's trouble, not the note's: going on would count every note
        # below as known and move the walk's place past them.
        raise
    except Exception:
        logger.exception("Could not store the post %.200r of %s", ap_id, remote_actor.id)
        return False


def sync_remote_actor(actor_id: str) -> dict:
    """Refresh a remote actor's profile and backfill its posts.

    Only a server whose posts are entries has its outbox read — a sibling, or a
    catalogue that says so in its NodeInfo. Another server's posts are not
    viewings, and showing them as such would be a lie.

    The outbox is read in two parts. What an account published most recently is
    at the top, so that is where a revisit looks — and it is the only way this
    server hears about an entry that was never delivered to it, which is every entry
    an import writes (see :mod:`fedi.services.entry_notes`) and every entry by an account
    nobody here follows. Below that is history, read downwards a stretch per run
    and remembered on the actor, because starting from the top every time reads
    the same newest pages for ever and never reaches the rest.

    ``more`` in the result says another stretch is waiting; ``retry_in``, how many
    seconds its host's budget wants before that stretch can get anywhere.
    """
    result = {
        "actor": actor_id,
        "stored": 0,
        "seen": 0,
        "read_outbox": False,
        "more": False,
    }
    if is_suspended(actor_id):
        log_evt("remote.sync.suspended", remote_actor=actor_id)
        return result

    try:
        data = fetch_actor(actor_id)
    except Exception as exc:
        log_evt("remote.sync.actor.failed", remote_actor=actor_id, error=str(exc))
        return result

    defaults = actor_defaults(actor_id, data)
    remote_actor, _ = FediRemoteActor.objects.update_or_create(id=actor_id, defaults=defaults)
    log_evt(
        "remote.sync.actor.ok",
        remote_actor=actor_id,
        moviebuff=defaults["is_moviebuff"],
        catalogue=defaults.get("is_catalogue", False),
    )

    outbox = data.get("outbox")
    if isinstance(outbox, dict):
        outbox = outbox.get("id")
    if not (defaults["is_moviebuff"] or defaults.get("is_catalogue")):
        # There is no outbox to read here, but the profile above was just
        # refreshed, and that is the whole of what this account gets. Saying so
        # is what starts the clock: without it every page view would ask for
        # this work again.
        FediRemoteActor.objects.filter(pk=remote_actor.pk).update(last_synced_at=timezone.now())
        return result
    outbox = peer_link(outbox)
    if not outbox:
        return result

    result["read_outbox"] = True

    # Read before a page is, because the walk below writes them as it goes: what
    # this run decides has to be decided against the state it started from.
    cursor, complete = remote_actor.outbox_cursor, remote_actor.outbox_complete

    def note_progress(next_url: str) -> None:
        """Record where the walk is, while it is still walking.

        A run that dies partway — a worker restart is enough — used to leave the
        account exactly as it found it, marked complete, while the notes it did
        store were already in. The next run's catch-up then met a top it knew,
        stopped there, and the stretch between the two was never read again: an
        import's worth of entries, absent for good. Written page by page, the
        worst a death costs is the pages read twice. The clock starts with the
        first page, so that a walk stopped at its time limit is not set off again
        by the next page drawn.
        """
        FediRemoteActor.objects.filter(pk=remote_actor.pk).update(
            outbox_cursor=next_url, outbox_complete=False, last_synced_at=timezone.now()
        )

    started = time.monotonic()
    deadline = started + STRETCH_SECONDS
    top = _read_stretch(
        remote_actor,
        outbox,
        max_pages=CATCHUP_MAX_PAGES,
        stop_when_known=True,
        remember=note_progress,
        deadline=deadline,
    )
    result["seen"], result["stored"] = top.seen, top.stored
    refused = top.wait is not None
    out_of_time = top.out_of_time

    if not top.caught_up and (complete or top.above_known):
        # The catch-up spent its whole budget on posts this server had never
        # seen, so the account has run further ahead than one pass holds — an
        # import writes hundreds at once — and what is under them is unread
        # again. It is picked up from where the catch-up stopped, above where a
        # history still being read had got to, which reads that history again:
        # the next catch-up would find this page known and go straight past the
        # pages between. A page ending on a known post is where the new ones end, and
        # a history being read keeps its place.
        cursor, complete = top.cursor, False
    if not complete:
        # The first run has no cursor of its own: the catch-up above just read
        # the top of this outbox, so history carries on from where it stopped.
        start = cursor or top.cursor
        if not start:
            # The catch-up ran out of pages. There is no history below it, unless
            # it was the budget that stopped it from reading any.
            complete = not refused
        elif refused or out_of_time:
            cursor = start
        else:
            older = _read_stretch(
                remote_actor,
                outbox,
                max_pages=HISTORY_MAX_PAGES,
                start_url=start,
                remember=note_progress,
                deadline=deadline,
            )
            result["seen"] += older.seen
            result["stored"] += older.stored
            # A stretch that read no page at all could not fetch the one it was
            # sent to. Keeping the cursor on that page tries it again next time,
            # rather than calling a history read finished that never happened.
            cursor = older.cursor if older.pages else start
            complete = bool(older.pages) and not older.cursor
            result["more"] = bool(older.pages) and bool(older.cursor)
            refused = refused or older.wait is not None
            out_of_time = older.out_of_time

    if refused:
        # Waiting for the whole window rather than a token, so that the stretch it
        # comes back for reads more than a page: a chain is counted in stretches.
        result["more"], result["retry_in"] = True, HOST_BUDGET.window
    if out_of_time:
        result["more"], result["retry_in"] = True, AFTER_A_LONG_STRETCH_SECONDS

    FediRemoteActor.objects.filter(pk=remote_actor.pk).update(
        last_synced_at=timezone.now(),
        outbox_cursor=cursor,
        outbox_complete=complete,
    )
    log_evt(
        "remote.sync.outbox.done",
        remote_actor=actor_id,
        seen=result["seen"],
        stored=result["stored"],
        complete=complete,
        seconds=int(time.monotonic() - started),
    )
    return result


def remote_actor_for(actor_id: str) -> FediRemoteActor | None:
    """Return the row for a peer's account, reading their profile if it is new.

    None for a suspended account: nothing of it is stored here.
    """
    if is_suspended(actor_id):
        return None
    remote_actor = FediRemoteActor.objects.filter(id=actor_id).first()
    if remote_actor is not None:
        return remote_actor
    try:
        data = fetch_actor(actor_id)
    except Exception as exc:
        log_evt("remote.record.actor.failed", remote_actor=actor_id, error=str(exc))
        return None
    return remember_actor(actor_id, data)


def remember_actor(actor_id: str, document: dict) -> FediRemoteActor | None:
    """Keep the row for a peer's account from a profile already read, if none is kept.

    For whoever reads the profile for a reason of their own — a follow coming
    in, a follow going out — so that an account that ever followed or was
    followed is one this server knows, and its account search finds, even if
    it never posts anything this server reads. None for a suspended account.
    """
    if is_suspended(actor_id):
        return None
    remote_actor = FediRemoteActor.objects.filter(id=actor_id).first()
    if remote_actor is not None:
        return remote_actor
    remote_actor, _ = FediRemoteActor.objects.get_or_create(
        id=actor_id, defaults=actor_defaults(actor_id, document)
    )
    return remote_actor


def delivered_blind(activity: dict, recipient: str) -> dict:
    """Return ``activity`` naming ``recipient``, if it reached their own inbox naming nobody.

    See :func:`fedi.audience.delivered_to`. Whoever an earlier copy of the same
    post was delivered to here stays named beside them: a post sent blind to two
    members arrives twice, once at each inbox.
    """
    if addressed(activity):
        return activity
    obj = activity.get("object")
    note_id = normalize_ap_id(obj.get("id") or "") if isinstance(obj, dict) else ""
    stored = (
        FediRemoteActivity.objects.filter(ap_id=activity.get("id") or "")
        .values_list("payload", flat=True)
        .first()
    )
    raw = (
        FediReply.objects.filter(ap_id=note_id).values_list("raw", flat=True).first()
        if note_id
        else None
    )
    held = (addressed(stored) | addressed({"object": raw})) - PUBLIC
    return delivered_to(activity, recipient, held=held)


def record_remote_activity(remote_actor_id: str, activity: dict, *, chase_answers=True):
    """Store a Note that arrived in the inbox from an account we follow.

    Keyed on the activity id, so the same delivery twice leaves one row
    (ActivityPub §7: delivery has to be idempotent) — and the row comes back
    either way, because a caller filing something else against the note needs
    it whether this delivery is the one that stored it or the second copy.
    """
    parsed = _note_of(activity)
    if parsed is None:
        return None

    remote_actor = remote_actor_for(remote_actor_id)
    if remote_actor is None:
        return None

    ap_id, payload = parsed
    stored = _store(remote_actor, ap_id, payload, chase_answers=chase_answers)
    if stored:
        log_evt("remote.record.stored", remote_actor=remote_actor_id, ap_id=ap_id)
    return FediRemoteActivity.objects.filter(ap_id=ap_id).first()


def keep_mention(
    remote_actor_id: str, activity: dict, document: dict, *, addressed_to: str = ""
) -> FediRemoteActivity | None:
    """Keep a note speaking to a member, from an account nobody here follows.

    A row and nothing more. Not filed under a title, hung in a thread, kept as a
    list or followed up its conversation: each of those would put a stranger's
    words on a page others read, or reach out, on nobody's word but theirs. Its
    page here reads it under the rule every peer's post is read by, which is
    what the member it was written to needs. See :mod:`fedi.services.mentions`.

    ``addressed_to`` is the member it has to name in its addressing, spelled as
    that rule spells them: a note naming them otherwise is one their page would
    refuse them. The account is known by the ``document`` that signed the
    delivery, and only once the note is kept.
    """
    parsed = _note_of(activity)
    if parsed is None:
        return None
    ap_id, payload = parsed
    if addressed_to and addressed_to not in addressed(payload):
        return None
    try:
        host = urlparse(remote_actor_id).hostname or ""
    except ValueError:
        return None
    if not _theirs_to_store(remote_actor_id, host, ap_id, payload):
        return None
    remote_actor = remember_actor(remote_actor_id, document)
    if remote_actor is None:
        return None
    kept, _ = FediRemoteActivity.objects.update_or_create(
        ap_id=ap_id,
        defaults={
            "remote_actor": remote_actor,
            "type": payload.get("type", "Create"),
            "payload": payload,
        },
    )
    # What saving read off the note would put it on timelines and hashtag
    # pages: kept for the member it speaks to, it is listed there by nobody
    # until somebody here follows its author, whose next copy says otherwise.
    FediRemoteActivity.objects.filter(pk=kept.pk).update(
        listed=False, about_a_title=False, hashtags=""
    )
    log_evt("remote.mention.kept", remote_actor=remote_actor_id, ap_id=ap_id)
    return kept


def holds_note(remote_actor_id: str, note_id) -> bool:
    """Whether a peer's note is kept here, so that their edit of it is too."""
    address = address_in(note_id)
    return (
        bool(address)
        and FediRemoteActivity.objects.filter(
            remote_actor_id__in=actor_spellings(remote_actor_id), object_id=address
        ).exists()
    )


def forget_remote_object(remote_actor_id: str, object_id: str) -> int:
    """Drop the stored activity for a Note its author deleted (ActivityPub §6.4)."""
    if not object_id:
        return 0
    removed, _ = FediRemoteActivity.objects.filter(
        remote_actor_id__in=actor_spellings(remote_actor_id), payload__object__id=object_id
    ).delete()
    forget_remote_review(remote_actor_id, object_id)
    forget_remote_tv_review(remote_actor_id, object_id)
    forget_remote_list(remote_actor_id, object_id)
    if removed:
        log_evt("remote.record.deleted", remote_actor=remote_actor_id, object_id=object_id)
    return removed


def sync_is_due(remote_actor: FediRemoteActor, *, ttl_hours: int = SYNC_TTL_HOURS) -> bool:
    """Return whether this actor is worth asking about again.

    Every cached account ages, not only the ones running MovieBuff: a page that
    no longer fetches a profile as it renders it is a page showing whatever the
    last refresh stored, and this is what decides that there was one.
    """
    if remote_actor.last_synced_at is None:
        return True
    return timezone.now() - remote_actor.last_synced_at > timedelta(hours=ttl_hours)
