"""Read the titles of a peer's list, out of band and within bounds.

A list sent by reference names its titles at an address of its own, and a title
names a work at the peer's address. Both are read here, by a worker, never while
a page is drawn and never from the inbox: what is owed is a column
(``FediRemoteList.read_after``) that a beat sweep reads, so a message the broker
loses or a worker that dies costs a delay and nothing else.

The walk keeps to the author's host, its page, item and time caps, and the
budget each host is given (:class:`fedi.services.host_budget.HostBudget`). A
public list is read unsigned, and only so: NeoDB answers a signature from a key
it does not hold with 401 rather than reading the request as anonymous.
"""

from __future__ import annotations

import logging
import math
import time
from collections import Counter
from datetime import datetime, timedelta
from typing import NamedTuple
from urllib.parse import urlparse

from django.db import DataError, IntegrityError, transaction
from django.db.models import Count, F, Window
from django.db.models.functions import RowNumber

from connectors.tmdb_connector import TmdbUnavailable
from fedi.audience import PUBLIC_AUDIENCE
from fedi.models import FediActor, FediRemoteList, FediRemoteListItem, ListItemUnmatched
from fedi.services.collections import collection_pages
from fedi.services.domains import is_suspended
from fedi.services.host_budget import HOST_BUDGET, site_of
from fedi.services.movies import movie_from_catalogue_object, movie_from_reference
from fedi.services.pieces import MOVIE_TYPE, TVSHOW_TYPE
from fedi.services.readers import asked_as, member_it_is_for
from fedi.services.remote_lists import (
    READ_DELAY,
    READ_LEASE,
    READ_SWEEP_LIMIT,
    READ_SWEEP_PER_HOST,
    REMOTE_LIST_ITEM_TRIES,
    REMOTE_LIST_MAX_ITEMS,
    REMOTE_LIST_MAX_PAGES,
    REMOTE_LIST_READ_SECONDS,
    REMOTE_LIST_READ_TRIES,
    REMOTE_LIST_RESOLVE_PER_RUN,
    REMOTE_LIST_RETRY_S,
    items_vouched_for,
    pending_items,
    replace_items,
    titles_owed,
    walk_owed,
)
from fedi.services.tv import (
    level_of,
    remember_tv_alias,
    subject_from_catalogue_object,
    subject_from_reference,
)
from fedi.utils import fetch_ap_object
from moviebuff.logs import log_evt
from movies.models import Movie
from tv.models import TvShow

logger = logging.getLogger(__name__)

# How soon a read comes back for what is left: titles still to look up, or a
# walk overtaken by a newer copy of the list.
AGAIN_S = 60


class ReadResult(NamedTuple):
    """What one read came to, and in how many seconds the next is owed."""

    outcome: str
    again_in: int | None


class Named(NamedTuple):
    """What a title's address names here."""

    movie: Movie | None = None
    show: TvShow | None = None
    unmatched: str = ""
    # Tried again on a later read, up to ``REMOTE_LIST_ITEM_TRIES``.
    failed: bool = False


class _Walk(NamedTuple):
    entries: list
    pages: int
    failed: bool
    # Seconds until the host's budget refills, when it ran out mid-walk.
    wait: float | None = None
    # Stopped at a cap with a page still named.
    capped: bool = False


def claimed_until(now: datetime) -> datetime:
    """When a claim made at ``now`` lets its list go; a read holds it by this stamp."""
    return now + READ_LEASE


def claim_due(*, now: datetime, limit: int = READ_SWEEP_LIMIT) -> list[int]:
    """Claim the lists whose titles are owed by ``now``, oldest first, and return them.

    A claim holds a list for ``READ_LEASE``, so that exactly one sweep queues its
    read, and so that a read lost on the way frees it when the hold runs out.
    Its read renews the hold as it starts (:func:`read_remote_list`).
    No site has more than ``READ_SWEEP_PER_HOST`` of these holds at a time, however
    many hosts it names (:func:`site_of`): one server with a thousand lists due
    would otherwise hold every other server's behind them, and one answering each
    request as slowly as it may would fill every worker, sweep after sweep. The
    share per server is taken in the database, the share per site of what that
    leaves here.
    """
    due = (
        FediRemoteList.objects.filter(read_after__lte=now)
        .annotate(
            turn=Window(
                RowNumber(),
                partition_by=[F("remote_actor__server")],
                order_by=[F("read_after").asc(), F("pk").asc()],
            )
        )
        .filter(turn__lte=READ_SWEEP_PER_HOST)
        .order_by("read_after", "pk")
        .values_list("pk", "remote_actor__server")
    )
    taken = _holds_per_site(now)
    chosen = []
    for pk, server in due.iterator():
        site = site_of(server)
        if taken[site] >= READ_SWEEP_PER_HOST:
            continue
        taken[site] += 1
        chosen.append(pk)
        if len(chosen) >= limit:
            break
    return [
        pk
        for pk in chosen
        if FediRemoteList.objects.filter(pk=pk, read_after__lte=now).update(
            read_after=claimed_until(now), read_held_until=claimed_until(now)
        )
    ]


def _holds_per_site(now: datetime) -> Counter[str]:
    """Count the reads each site has queued or running, a read lost with its hold not counted."""
    holds = (
        FediRemoteList.objects.filter(read_held_until__gt=now)
        .order_by()
        .values_list("remote_actor__server")
        .annotate(reads=Count("pk"))
    )
    per_site: Counter[str] = Counter()
    for server, reads in holds:
        per_site[site_of(server)] += reads
    return per_site


def read_remote_list(
    remote_list_id: int, *, now: datetime, claim: datetime | None = None
) -> ReadResult:
    """Walk a peer's list if its titles are owed, look up what is pending, and reschedule.

    ``claim`` is the stamp of the claim that queued the read. The read holds the
    list from when it starts, as long as that claim is still the list's: a read
    that waited in the queue past its hold, its list claimed again meanwhile,
    leaves it to the read of that newer claim.
    """
    if claim is not None and not FediRemoteList.objects.filter(
        pk=remote_list_id, read_after=claim
    ).update(read_after=claimed_until(now), read_held_until=claimed_until(now)):
        return ReadResult("claimed_again", None)
    row = FediRemoteList.objects.select_related("remote_actor").filter(pk=remote_list_id).first()
    if row is None:
        return ReadResult("gone", None)
    if is_suspended(row.remote_actor_id):
        FediRemoteList.objects.filter(pk=row.pk).update(read_after=None, read_held_until=None)
        return ReadResult("suspended", None)
    outcome, again_in = "read", None
    started = time.monotonic()
    deadline = started + REMOTE_LIST_READ_SECONDS
    if walk_owed(row):
        outcome, again_in = _walk_and_keep(row, deadline)
    if outcome == "gone":
        return ReadResult(outcome, None)
    if outcome != "paused":
        wait = _look_up(row, deadline)
        if wait is not None:
            again_in = _later(again_in, wait)
        elif pending_items(row).exists():
            again_in = _later(again_in, AGAIN_S)
    # From when the read ended: counted from its start, one that took longer than
    # its next delay would be due again as it ends, and hold a worker for good.
    _reschedule(row.pk, again_in, now=now + timedelta(seconds=time.monotonic() - started))
    log_evt("remote.list.read", remote_list=row.pk, outcome=outcome, again_in=again_in)
    return ReadResult(outcome, again_in)


def _later(one: float | None, other: float) -> int:
    """Return the later of two delays: a walk that failed keeps its retry schedule."""
    return math.ceil(max(one or 0, other))


def _walk_and_keep(row: FediRemoteList, deadline: float) -> tuple[str, int | None]:
    wanted = row.updated
    author = row.remote_actor_id
    member = None
    if row.audience != PUBLIC_AUDIENCE:
        member = asked_as(
            member_it_is_for(row.audience, author, row.addressees), author, row.items_url
        )
        if member is None:
            FediRemoteList.objects.filter(pk=row.pk).update(items_tries=REMOTE_LIST_READ_TRIES)
            return "nobody", None
    # Counted before it is made, so that a walk its worker was stopped in spends a
    # try like any other that failed, rather than none for ever.
    tries = _walk_started(row.pk)
    if tries is None:
        return "gone", None
    if member is None:
        # Not as a follower, even when refused unsigned: what NeoDB shows a follower of
        # a public collection is not what it shows everyone, and the titles of a
        # public list are shown here to everyone.
        walk = _walk(row, member=None, deadline=deadline)
    else:
        walk = _signed_walk(row, member, deadline)
    if walk.wait is not None:
        # Not a try: the walk starts again from its first page.
        FediRemoteList.objects.filter(pk=row.pk, items_tries__gt=0).update(
            items_tries=F("items_tries") - 1
        )
        return "paused", math.ceil(walk.wait)
    if walk.failed:
        return _walk_failed(tries)
    try:
        with transaction.atomic():
            locked = FediRemoteList.objects.select_for_update().filter(pk=row.pk).first()
            if locked is None:
                # Superseded, taken down or pruned while its pages were read.
                return "gone", None
            if locked.updated > wanted:
                # A newer copy arrived meanwhile; what was read is the older one's.
                return "overtaken", AGAIN_S
            cut = replace_items(locked, walk.entries)
            locked.items_updated, locked.items_tries = wanted, 0
            locked.items_capped = walk.capped or cut
            locked.save(update_fields=["items_updated", "items_tries", "items_capped"])
    except (DataError, IntegrityError) as exc:
        # Pages the database refuses would be refused at every try.
        log_evt("remote.list.refused", remote_list=row.pk, reason="data", error=str(exc))
        return _walk_failed(tries)
    return "read", None


def _walk_started(remote_list_id: int) -> int | None:
    """Count a walk of the list as tried, and return its tries; ``None`` once it is gone."""
    with transaction.atomic():
        locked = FediRemoteList.objects.select_for_update().filter(pk=remote_list_id).first()
        if locked is None:
            return None
        locked.items_tries += 1
        locked.save(update_fields=["items_tries"])
    return locked.items_tries


def _walk_failed(tries: int) -> tuple[str, int | None]:
    """Say when the walk that failed at its ``tries``-th try is owed again, if it is.

    As NeoDB does: a page that failed changes nothing.
    """
    if tries >= REMOTE_LIST_READ_TRIES:
        return "gave_up", None
    return "failed", REMOTE_LIST_RETRY_S[tries - 1]


def _signed_walk(row: FediRemoteList, member: FediActor, deadline: float) -> _Walk:
    """Read a list's pages as ``member``, from where the list's own document puts them.

    A signature opens whatever the author's server lets that member read, whoever
    it belongs to there, so the address it is lent to is not the one a post
    named: it is the one the list's document gives, read as the same member and
    attributed to the list's author.
    """
    allowed, wait, _left = HOST_BUDGET.consume(row.remote_actor.host.lower())
    if not allowed:
        return _Walk([], 0, failed=False, wait=wait)
    items_url = items_vouched_for(row, fetch_ap_object(row.href, signer=member))
    if not items_url:
        log_evt("remote.list.unvouched", remote_list=row.pk)
        return _Walk([], 0, failed=True)
    return _walk(row, member=member, items_url=items_url, deadline=deadline)


def _walk(
    row: FediRemoteList, *, member: FediActor | None, items_url: str = "", deadline: float
) -> _Walk:
    """Read a list's pages, as ``member`` or unsigned, within its caps and its host's budget.

    It fails when no page could be read, or when one that names a next page was
    the last that could be and no cap stopped it. An empty collection is one
    empty page, and is no failure.
    """
    items_url = items_url or row.items_url
    host = (urlparse(items_url).hostname or "").lower()
    # Every request, not every page: reaching the first page may take three.
    admit = HOST_BUDGET.admitting(host)
    pages = collection_pages(
        items_url,
        reference_uri=row.remote_actor_id,
        max_pages=REMOTE_LIST_MAX_PAGES,
        signer=member,
        signed=member is not None,
        admit=admit,
    )
    entries: list = []
    read = 0
    following = ""
    capped = False
    try:
        while True:
            try:
                items, following = next(pages)
            except StopIteration:
                break
            read += 1
            entries.extend(items)
            if not following:
                break
            if (
                len(entries) >= REMOTE_LIST_MAX_ITEMS
                or read >= REMOTE_LIST_MAX_PAGES
                or time.monotonic() >= deadline
            ):
                capped = True
                break
    finally:
        pages.close()
    if admit.wait is not None:
        # Counted as no try: the walk starts again from its first page.
        return _Walk([], read, failed=False, wait=admit.wait)
    failed = read == 0 or (bool(following) and not capped)
    return _Walk(entries, read, failed=failed, capped=capped)


def _look_up(row: FediRemoteList, deadline: float) -> float | None:
    """Look up the pending titles of ``row``; return how soon to carry on, if it stopped short.

    A title that cannot be looked up, whatever the reason, is a failed try at it
    and no more: the titles after it are still looked up.
    """
    host = row.remote_actor.host.lower()
    # Every try spent, the last of them cut short with its worker.
    pending_items(row).filter(tries__gte=REMOTE_LIST_ITEM_TRIES).update(
        unmatched=ListItemUnmatched.UNREADABLE
    )
    # The least tried first, so that a run of titles that keep failing does not
    # stand for ever in front of those never asked about.
    hrefs = list(
        pending_items(row)
        .order_by("tries", "position")
        .values_list("work_url", flat=True)[:REMOTE_LIST_RESOLVE_PER_RUN]
    )
    for href in hrefs:
        if time.monotonic() >= deadline:
            return AGAIN_S
        tried = False
        try:
            named = work_named_by(href, author_host=host, allow_fetch=False)
            if named == Named():
                if _host_of(href) == host:
                    allowed, wait, _left = HOST_BUDGET.consume(host)
                    if not allowed:
                        return wait
                # Counted before it is made, so that a read cut short on it counts it too.
                _pending_at(row, href).update(tries=F("tries") + 1)
                tried = True
                named = work_named_by(href, author_host=host, allow_fetch=True)
        except Exception:
            logger.exception("Looking up title %s of remote list %s failed", href, row.pk)
            if not tried:
                _pending_at(row, href).update(tries=F("tries") + 1)
            named = Named(failed=True)
        _keep(row, href, named)
    return None


def _host_of(href: str) -> str:
    return (urlparse(href).hostname or "").lower()


def work_named_by(href: str, *, author_host: str, allow_fetch: bool) -> Named:
    """Say what a title's address on a peer's list names here.

    Ours, or an address already paired, without asking anybody; otherwise, when
    allowed, the document at the address, read once for both kinds of work, and
    only on the list's own server.
    """
    if (movie := movie_from_reference(href, allow_fetch=False)) is not None:
        return Named(movie=movie)
    if (subject := subject_from_reference(href, allow_fetch=False)) is not None:
        if level_of(subject) == "show":
            return Named(show=subject)
        return Named(unmatched=ListItemUnmatched.OTHER)
    if not allow_fetch:
        return Named()
    if _host_of(href) != author_host:
        return Named(unmatched=ListItemUnmatched.UNREADABLE)
    data = fetch_ap_object(href)
    if not isinstance(data, dict) or data.get("id") != href:
        # A document is only allowed to speak for the address it was fetched from.
        return Named(failed=True)
    if data.get("type") == MOVIE_TYPE:
        try:
            movie = movie_from_catalogue_object(data, fetched_from=href)
        except TmdbUnavailable:
            return Named(failed=True)
        if movie is None:
            return Named(unmatched=ListItemUnmatched.UNREADABLE)
        return Named(movie=movie)
    if data.get("type") == TVSHOW_TYPE:
        try:
            subject = subject_from_catalogue_object(data)
        except TmdbUnavailable:
            return Named(failed=True)
        if subject is None or level_of(subject) != "show":
            return Named(unmatched=ListItemUnmatched.UNREADABLE)
        remember_tv_alias(subject, href)
        return Named(show=subject)
    # A season, a book, a record: whole films and series only.
    return Named(unmatched=ListItemUnmatched.OTHER)


def _pending_at(row: FediRemoteList, href: str):
    """The items of ``row`` still pending at ``href``.

    By address and not by row, so that titles a newer copy of the list brought
    in meanwhile are written to as well, and none it dropped is written back.
    """
    return FediRemoteListItem.objects.filter(
        list_id=row.pk, work_url=href, movie__isnull=True, show__isnull=True, unmatched=""
    )


def _keep(row: FediRemoteList, href: str, named: Named) -> None:
    """Write what ``href`` names onto the items still pending at it; its try is already counted."""
    pending = _pending_at(row, href)
    if named.failed:
        pending.filter(tries__gte=REMOTE_LIST_ITEM_TRIES).update(
            unmatched=ListItemUnmatched.UNREADABLE
        )
    elif named != Named():
        pending.update(movie=named.movie, show=named.show, unmatched=named.unmatched)


def _reschedule(remote_list_id: int, again_in: int | None, *, now: datetime) -> None:
    """Set when the list is next read, from what it owes as it stands now.

    Read under its lock: a post that arrived during the read may owe more than
    the read knew of, and leaves a held list's schedule alone.
    """
    with transaction.atomic():
        row = FediRemoteList.objects.select_for_update().filter(pk=remote_list_id).first()
        if row is None:
            return
        if titles_owed(row):
            delay = timedelta(seconds=again_in) if again_in else READ_DELAY
            row.read_after = now + delay
        else:
            row.read_after = None
        row.read_held_until = None
        row.save(update_fields=["read_after", "read_held_until"])
