"""Pull a followed account's own posts so its profile is not blank.

Mastodon skips this; here the outbox is read bounded, from interpretable servers only.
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
from fedi.models import NOTE_ID_MAX, FediRemoteActivity, FediRemoteActor, FediReply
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

# Verbs that carry a Note we can show. Anything else is another server's business and is left
# alone.
STORED_TYPES = ("Create", "Update")

SYNC_TTL_HOURS = 6

# A catch-up (a few pages off the top, stopped at the first with nothing new) is the common
# case; history is read a stretch at a time.
CATCHUP_MAX_PAGES = 5
HISTORY_MAX_PAGES = 40
# Of one page. NeoDB's hold 100, and a megabyte holds thousands: what a stretch is stopped by
# comes between pages, so one page is what it cannot be stopped inside.
PAGE_NOTES_MAX = 200

# Seconds one run reads before stopping itself, short of the worker kill limit
# (fedi.tasks.OUTBOX_STRETCH_TIME_LIMIT): a run killed there asks for no next one.
STRETCH_SECONDS = 7 * 60
# How long the run after one that took all that time waits. Longer than a host's budget takes
# to refill, since what a slow server is held to is the share it gets.
AFTER_A_LONG_STRETCH_SECONDS = 30 * 60

# Longer than the retries of a held entry add up to, so that reading a note again while it
# waits sets off no second chain beside the first.
HELD_ENTRY_SECONDS = 2 * 60 * 60
# Notes one site may set off in that time: a page holds thousands, each nine reads and a queue
# place.
HELD_ENTRIES_PER_SITE = 20


def actor_defaults(actor_id: str, data: dict, *, probe_software: bool = True) -> dict:
    """Return the profile fields worth keeping for any remote actor.

    ``probe_software`` off skips the nodeinfo request, for an actor already on file.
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
        # A bare IRI would cost one fetch each. The inbox brings the object along next time the
        # account posts, so it is not worth the traffic.
        return None
    ap_id = activity.get("id")
    if not isinstance(ap_id, str):
        return None
    if activity.get("type") == "Note":
        # NeoDB's outbox holds the posts themselves, not the activities: wrap the post as the
        # activity that would carry it.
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

    ``chase_answers`` is off for a post fetched *because* something answered it.
    """
    if not _theirs_to_store(remote_actor.id, remote_actor.host, ap_id, payload):
        return False
    if not _for_us(remote_actor, payload.get("object")):
        return False
    obj = carrying_addressing(payload, payload.get("object"))
    # A list is kept with the post that carries it or not at all: one whose post the database
    # refuses would be carried by none, and nothing would let it go.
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
    # Filed against the subject now, while the payload is at hand: pages must not resolve or
    # fetch a subject inline.
    if isinstance(obj, dict):
        if left is None or not _held_entry_waits(activity):
            try:
                file_entry(remote_actor, obj)
            except TITLE_UNANSWERED:
                if not _file_once_answered(activity) and left is not None:
                    left.append(ap_id)
        file_under_title(activity, obj)
        if chase_answers:
            # Imported here because what fetches a post a reply answers is what stores one, so
            # naming it up top would close the circle.
            from fedi.answers import chase_answered_note

            chase_answered_note(obj, named_from=remote_actor.id)
        # An answer is a post in the feed and a line in a thread under what it answers. It is
        # both, and this is where the second one is written.
        keep_answer_in_thread(remote_actor, obj)
    return created


def file_entry(remote_actor: FediRemoteActor, obj: dict, *, allow_fetch: bool = True) -> bool:
    """File a note under the title it is about, and say whether it came to an entry.

    Raises :data:`TITLE_UNANSWERED` when the title waits on TMDB or a server.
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

    Says whether a worker has it; past its site's share none is asked.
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
    """Say no worker is at that note's filing, so a later read may ask one."""
    cache.delete(_held_entry_key(remote_actor_id, note_id))


def file_held_entry(remote_actor_id: str, note_id: str) -> bool:
    """File against its title the entry this server holds for a peer's note, as last stored.

    Raises :data:`TITLE_UNANSWERED` while nobody can answer for the title.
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

    A catalogue's books, records and games are not; its films, series and lists are.
    """
    if not isinstance(obj, dict):
        return False
    if remote_actor.is_moviebuff or not remote_actor.is_catalogue:
        return True
    return bool(catalogue_tag(obj)) or bool(list_envelope_in(obj))


def file_under_title(activity, obj: dict) -> None:
    """Point an entry at a title that did not exist when the entry was stored.

    Runs after the two filers, which bring in unseen titles, and only for entries still unfiled.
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
    spread_to_answers(
        activity.object_id,
        movie_id=getattr(movie, "pk", None),
        show_id=getattr(show, "pk", None),
    )


class _Read(NamedTuple):
    """What one stretch of an outbox came to."""

    pages: int
    seen: int
    stored: int
    cursor: str
    # Whether the walk ran out of notes rather than budget: one stopped on budget has more
    # above, which reopens the history below.
    caught_up: bool
    # Seconds until its host has room, when its budget stopped the stretch.
    wait: float | None = None
    # Whether it stopped at its deadline with more to read.
    out_of_time: bool = False
    # Whether the last page read with notes on it ended on one this server did not have, so
    # that what lies under it may be new as well, or left a note to read again.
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

    Stops at a page of only known notes, or at a note whose title nobody can answer yet.
    """
    pages = seen = stored = 0
    cursor = ""
    caught_up = False
    stopped_on_a_page = False
    out_of_time = False
    saw_notes = knew_some = False
    reading = start_url
    # Every request and the time its answer takes, from the budget every other read of that
    # host draws on.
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
            # Asked before storing: an id no database takes is _store's to refuse per note.
            # Only the last note says the new ones end here.
            knew_some = FediRemoteActivity.objects.filter(
                ap_id__in=[
                    ap_id
                    for ap_id, _payload in notes[:PAGE_NOTES_MAX]
                    if not holds_unstorable_text(ap_id)
                ][-1:]
            ).exists()
        elif stop_when_known:
            # A walk only goes on from a page with something new on it, so the known note that
            # page ended on was not where the new ones end.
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

    Filing runs after the commit: an unfileable note stays kept.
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
        # The database's trouble, not the note's: going on would count every note below as
        # known and move the walk's place past them.
        raise
    except Exception:
        logger.exception("Could not store the post %.200r of %s", ap_id, remote_actor.id)
        return False


def sync_remote_actor(actor_id: str) -> dict:
    """Refresh a remote actor's profile and backfill its posts.

    Outbox only for a sibling or catalogue (NodeInfo); ``retry_in`` is the host budget's wait.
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
        # No outbox to read, but the profile was just refreshed: saying so starts the clock, or
        # every page view asks again.
        FediRemoteActor.objects.filter(pk=remote_actor.pk).update(last_synced_at=timezone.now())
        return result
    outbox = peer_link(outbox)
    if not outbox:
        return result

    result["read_outbox"] = True

    # Read before a page is, because the walk below writes them as it goes: what this run
    # decides has to be decided against the state it started from.
    cursor, complete = remote_actor.outbox_cursor, remote_actor.outbox_complete

    def note_progress(next_url: str) -> None:
        """Record where the walk is, while it is still walking.

        A run dying mid-walk would leave the account complete with a gap never read.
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
        # The catch-up spent its budget on unseen posts: resume from where it stopped, above a
        # history in progress (the next catch-up would skip the pages between).
        cursor, complete = top.cursor, False
    if not complete:
        # The first run has no cursor of its own: the catch-up above just read the top of this
        # outbox, so history carries on from where it stopped.
        start = cursor or top.cursor
        if not start:
            # The catch-up ran out of pages. There is no history below it, unless it was the
            # budget that stopped it from reading any.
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
            # A stretch that read no page could not fetch its page: keep the cursor there to
            # retry.
            cursor = older.cursor if older.pages else start
            complete = bool(older.pages) and not older.cursor
            result["more"] = bool(older.pages) and bool(older.cursor)
            refused = refused or older.wait is not None
            out_of_time = older.out_of_time

    if refused:
        # Waiting for the whole window rather than a token, so that the stretch it comes back
        # for reads more than a page: a chain is counted in stretches.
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

    For a follow in either direction; None for a suspended account.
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

    Earlier recipients of the same blind post stay named (:func:`fedi.audience.delivered_to`).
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

    Idempotent on the activity id (ActivityPub §7); the row comes back either way.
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

    A row only: no title, thread, list or chase, so a stranger's word reaches no page.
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
    kept = _kept_off_every_page(remote_actor, ap_id, payload)
    log_evt("remote.mention.kept", remote_actor=remote_actor_id, ap_id=ap_id)
    return kept


def keep_opened(remote_actor: FediRemoteActor, note: dict) -> FediRemoteActivity | None:
    """Keep a peer's note a member opened here, for them to answer: a row only, as a mention is."""
    parsed = _note_of(note)
    if parsed is None:
        return None
    ap_id, payload = parsed
    if not _theirs_to_store(remote_actor.id, remote_actor.host, ap_id, payload):
        return None
    return _kept_off_every_page(remote_actor, ap_id, payload)


def _kept_off_every_page(remote_actor, ap_id: str, payload: dict) -> FediRemoteActivity:
    kept, _ = FediRemoteActivity.objects.update_or_create(
        ap_id=ap_id,
        defaults={
            "remote_actor": remote_actor,
            "type": payload.get("type", "Create"),
            "payload": payload,
        },
    )
    # Saving read off the note would put it on timelines and hashtag pages: kept for the member
    # only, until somebody follows its author.
    FediRemoteActivity.objects.filter(pk=kept.pk).update(
        listed=False, about_a_title=False, hashtags=""
    )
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
    address = address_in(object_id)[:NOTE_ID_MAX]
    if not address:
        return 0
    removed, _ = FediRemoteActivity.objects.filter(
        remote_actor_id__in=actor_spellings(remote_actor_id), object_id=address
    ).delete()
    forget_remote_review(remote_actor_id, object_id)
    forget_remote_tv_review(remote_actor_id, object_id)
    forget_remote_list(remote_actor_id, object_id)
    if removed:
        log_evt("remote.record.deleted", remote_actor=remote_actor_id, object_id=object_id)
    return removed


def sync_is_due(remote_actor: FediRemoteActor, *, ttl_hours: int = SYNC_TTL_HOURS) -> bool:
    """Return whether this actor is worth asking about again.

    Every cached account ages, not only MovieBuff ones.
    """
    if remote_actor.last_synced_at is None:
        return True
    return timezone.now() - remote_actor.last_synced_at > timedelta(hours=ttl_hours)
