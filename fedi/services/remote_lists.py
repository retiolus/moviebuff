"""Keep the lists a peer publishes: NeoDB's collections, and other MovieBuff servers' lists.

A list travels as a post. Its ``Note`` carries, in ``relatedWith``, a ``Shelf``
with no ``shelfType`` (see :func:`fedi.services.pieces.list_envelope_in`), and
that post is kept as any other is (:func:`fedi.services.remote_sync._store`).
What a post cannot hold is the list's state and its titles: they are kept here,
one row per list, keyed on the post that carries it.

A list re-addressed by its author is withdrawn and posted again, at a new
address, carrying the same list. The two posts may arrive in either order, and
the older one goes, its post with it, so that a lost ``Delete`` leaves neither a
stray copy beside the list nor a wider old copy of a list since narrowed.

The titles are read by a worker, never here: see
:mod:`fedi.services.remote_list_reading`.
"""

from __future__ import annotations

import html
import logging
import re
from collections.abc import Iterable
from datetime import timedelta
from urllib.parse import urlparse

from django.db import DataError, IntegrityError, transaction
from django.db.models import Exists, F, OuterRef, Q, QuerySet
from django.db.models.functions import Coalesce
from django.utils import timezone
from django.utils.dateparse import parse_datetime

from fedi.audience import (
    DIRECT_AUDIENCE,
    FOLLOWERS_AUDIENCE,
    PUBLIC_AUDIENCE,
    addressees_of,
    audience_of,
    carrying_addressing,
    is_listed,
)
from fedi.models import (
    NOTE_ID_MAX,
    FediBoost,
    FediFollowing,
    FediRemoteActivity,
    FediRemoteActor,
    FediRemoteList,
    FediRemoteListItem,
    note_id_of,
)
from fedi.services.host_budget import site_of
from fedi.services.pieces import (
    SHELF_ITEM_TYPE,
    list_envelope_in,
    list_name,
    markup_stripped,
    plain_text,
)
from fedi.utils import actor_spellings, normalize_ap_id, same_actor, storable
from moviebuff.logs import log_evt

REMOTE_LIST_MAX_ITEMS = 1000
REMOTE_LIST_MAX_PAGES = 20
# What one read may spend on the walk and the look-ups together, checked between
# two fetches: what each of them spends is taken from a worker every other peer and
# the inbox wait for.
REMOTE_LIST_READ_SECONDS = 120
# How often a list whose author nobody here follows is asked about again, at most.
# Their server sends a Delete to followers alone, so asking is the only way a list
# they took down or narrowed stops being shown here.
LIST_CHECK_EVERY = timedelta(days=1)
# A wait before each try after the first, so that the two cannot disagree.
REMOTE_LIST_RETRY_S = (300, 1800)
REMOTE_LIST_READ_TRIES = len(REMOTE_LIST_RETRY_S) + 1
REMOTE_LIST_RESOLVE_PER_RUN = 50
REMOTE_LIST_ITEM_TRIES = 3
# NeoDB sends an Update for every title added or moved, so a list built ten
# titles at a time is read once, a minute after the burst.
READ_DELAY = timedelta(seconds=60)
# The bound on a whole read, kept by stopping its worker: past the last fetch
# ``REMOTE_LIST_READ_SECONDS`` lets start, and what a title then asks of TMDB.
READ_TIME_LIMIT = timedelta(minutes=3)
# Longer than any read can run, so that a list is never read twice at once, and a
# read that dies frees its list once this runs out.
READ_LEASE = timedelta(minutes=10)
READ_SWEEP_LIMIT = 20
# How many reads, queued or running, one site (:func:`site_of`) may have at a time,
# whatever its hosts. One, so that no single site can fill two workers.
READ_SWEEP_PER_HOST = 1
# What one account, and one site whatever its accounts and hosts, may have this
# server keep and read of their lists.
REMOTE_LISTS_PER_ACTOR = 500
REMOTE_LIST_ITEMS_PER_ACTOR = 20_000
REMOTE_LISTS_PER_SITE = 5_000
REMOTE_LIST_ITEMS_PER_SITE = 100_000
DESCRIPTION_MAX, NOTE_MAX = 5000, 1000
# PostgreSQL's integer.
TOTAL_MAX = 2**31 - 1

logger = logging.getLogger(__name__)

# An older post of a list this server holds under a newer one: not kept at all.
SUPERSEDED = "superseded"
# A post of a list this server holds as it says, or newer, and no wider: the
# post already held stands for it.
UNCHANGED = "unchanged"

# Who reads a post, narrowest last.
_REACH = {PUBLIC_AUDIENCE: 0, FOLLOWERS_AUDIENCE: 1, DIRECT_AUDIENCE: 2}

# Where urlparse and a browser may read two different hosts in one address: a
# backslash ends the host for a browser and not for urlparse, and whitespace and
# controls are dropped by one and kept by the other.
_READ_TWO_WAYS = re.compile(r"[\\\x00-\x20\x7f]")


def on_site(site: str, field: str = "remote_actor__server") -> Q:
    """Match the rows whose server, at ``field``, is ``site`` or a name below it.

    ``field`` holds a server spelled by :func:`fedi.models.host_name`, as
    ``FediRemoteActor.server`` does: a handle's host is spelled as its server
    wrote it, and one spelling a match missed would count under no site at all.
    """
    return Q(**{field: site}) | Q(**{f"{field}__endswith": f".{site}"})


class _Refused(Exception):
    """A list Note this server does not keep as a list, and why."""


class _TooMany(Exception):
    """A list beyond what this server keeps of one account's."""


def _description(envelope: dict) -> str:
    """Return the envelope's ``content`` as plain text, by the type it says it is.

    ActivityStreams takes ``content`` for HTML unless told otherwise. NeoDB writes
    Markdown and says so, and we write plain text and say so: both are kept as
    typed, since a Markdown brief reads as itself.
    """
    content = envelope.get("content")
    if envelope.get("mediaType") in ("text/plain", "text/markdown"):
        return plain_text(content, DESCRIPTION_MAX)
    if not isinstance(content, str):
        return ""
    return plain_text(html.unescape(markup_stripped(content)), DESCRIPTION_MAX)


def _address(value, host: str) -> str:
    """Return ``value`` when it is an https address on ``host`` that fits its column."""
    if isinstance(value, dict):
        value = value.get("id")
    if not isinstance(value, str) or len(value) > NOTE_ID_MAX or _READ_TWO_WAYS.search(value):
        return ""
    try:
        parsed = urlparse(value)
    except ValueError:
        return ""
    if parsed.scheme != "https" or (parsed.hostname or "") != host.lower():
        return ""
    if "@" in parsed.netloc:
        # A name and password before the host, which is how a host gets hidden.
        return ""
    return value


def _attributed(value) -> str:
    if isinstance(value, dict):
        value = value.get("id")
    return value if isinstance(value, str) else ""


def _moment(value):
    """Return ``value`` as an aware datetime in UTC, or ``None``."""
    try:
        moment = parse_datetime(value)
    except (ValueError, TypeError):
        return None
    if moment is None or not timezone.is_aware(moment):
        return None
    return storable(moment)


def _total(value) -> int:
    if isinstance(value, bool) or not isinstance(value, int) or not 0 <= value <= TOTAL_MAX:
        return 0
    return value


def _read(remote_actor: FediRemoteActor, payload: dict) -> dict:
    """Return the columns a list Note fills, or raise :class:`_Refused`."""
    obj = carrying_addressing(payload, payload.get("object"))
    envelope = list_envelope_in(obj) if isinstance(obj, dict) else {}
    if not envelope:
        raise _Refused("no_list")
    host = remote_actor.host
    note_id = _address(obj.get("id"), host)
    if not note_id:
        raise _Refused("note_address")
    if not same_actor(_attributed(obj.get("attributedTo")), remote_actor.id):
        raise _Refused("note_author")
    list_id = _address(envelope.get("id"), host)
    if not list_id:
        raise _Refused("list_address")
    author = envelope.get("attributedTo")
    if author is not None and not same_actor(_attributed(author), remote_actor.id):
        raise _Refused("list_author")
    published = _moment(envelope.get("published"))
    updated = _moment(envelope.get("updated")) if "updated" in envelope else published
    if published is None or updated is None:
        raise _Refused("dates")
    # A claim of the future is one this server disproves by holding the post today.
    now = timezone.now()
    published, updated = min(published, now), min(updated, now)
    entries = envelope.get("orderedItems")
    # Imported here: the spoiler guard reads the catalogue, which reaches the
    # domain blocks, and those schedule this module's reads.
    from fedi.spoilers import content_warning

    return {
        "note_id": normalize_ap_id(note_id),
        "list_id": normalize_ap_id(list_id),
        "href": list_id,
        "name": list_name(envelope),
        "description": _description(envelope),
        "warning": content_warning(obj),
        "audience": audience_of(payload),
        "listed": is_listed(payload),
        "addressees": addressees_of(payload),
        "published": published,
        "updated": updated,
        "total": _total(envelope.get("totalItems")),
        "items_url": _address(envelope.get("first") or envelope.get("items"), host),
        "entries": entries if isinstance(entries, list) else None,
    }


def items_vouched_for(row: FediRemoteList, document) -> str:
    """Return where the list's own document says its titles are, or ``""``.

    ``document`` is what the list's address answered. It speaks for the list only
    when it is that list and its author's, and the address it gives is on the
    author's host like any other.
    """
    if not isinstance(document, dict) or not isinstance(document.get("id"), str):
        return ""
    if normalize_ap_id(document["id"]) != row.list_id:
        return ""
    if not same_actor(_attributed(document.get("attributedTo")), row.remote_actor_id):
        return ""
    return _address(document.get("first") or document.get("items"), row.remote_actor.host)


def _narrower(said: dict, row: FediRemoteList) -> bool:
    """Whether a post reaches fewer than the copy held, which is honoured whatever its date."""
    said_reach, held_reach = _REACH.get(said["audience"], 2), _REACH.get(row.audience, 2)
    if said_reach != held_reach:
        return said_reach > held_reach
    if said["audience"] == PUBLIC_AUDIENCE:
        return row.listed and not said["listed"]
    if said["audience"] == DIRECT_AUDIENCE:
        return set(said["addressees"].split()) < set(row.addressees.split())
    return False


def _forget_carriers(remote_actor: FediRemoteActor, note_id: str) -> None:
    FediRemoteActivity.objects.filter(remote_actor=remote_actor, object_id=note_id).delete()


def absorb_list_note(remote_actor: FediRemoteActor, payload: dict) -> FediRemoteList | str | None:
    """Keep the list a peer's post carries, and say what became of it.

    Its row when the post moved the list on or narrowed it, and then it is the
    one post to keep of it (:func:`keep_carrier`). ``None`` when the post is not
    kept as a list: it stays an ordinary post, and a walk of the author's outbox
    carries on with the next one. ``SUPERSEDED`` when this server holds the same
    list under a newer post, and this one is not to be kept at all.
    ``UNCHANGED`` when it says nothing the post already held does not.

    Raises :class:`IntegrityError` when another post of the list took its row
    twice over, so that its caller tries the post again later rather than keep
    it as an ordinary post beside the list's.
    """
    try:
        said = _read(remote_actor, payload)
    except _Refused as refusal:
        log_evt("remote.list.refused", remote_actor=remote_actor.id, reason=str(refusal))
        return None
    except Exception:
        logger.exception("A list from %s could not be read", remote_actor.id)
        return None
    try:
        try:
            return _absorb(remote_actor, dict(said))
        except IntegrityError:
            # A post of the same list wrote its first row at the same moment.
            # That row is committed by now, and this post takes its turn on it.
            return _absorb(remote_actor, dict(said))
    except _TooMany:
        log_evt("remote.list.refused", remote_actor=remote_actor.id, reason="too_many")
    except _Refused as refusal:
        log_evt(
            "remote.list.spoof",
            remote_actor=remote_actor.id,
            note_id=said["note_id"],
            reason=str(refusal),
        )
    except IntegrityError:
        log_evt("remote.list.race", remote_actor=remote_actor.id, note_id=said["note_id"])
        raise
    except DataError as exc:
        log_evt("remote.list.refused", remote_actor=remote_actor.id, reason="data", error=str(exc))
    except Exception:
        logger.exception("A list from %s could not be kept", remote_actor.id)
    return None


@transaction.atomic
def _absorb(remote_actor: FediRemoteActor, said: dict) -> FediRemoteList | str:
    note_id = said["note_id"]
    row = FediRemoteList.objects.select_for_update().filter(note_id=note_id).first()
    if row is not None and row.remote_actor_id != remote_actor.id:
        raise _Refused("another_author")
    if row is not None and row.updated >= said["updated"]:
        _schedule(row)
        if not _narrower(said, row):
            return UNCHANGED
        row.audience, row.listed, row.addressees = (
            said["audience"],
            said["listed"],
            said["addressees"],
        )
        row.save(update_fields=["audience", "listed", "addressees"])
        return row
    rival = (
        FediRemoteList.objects.select_for_update()
        .filter(remote_actor=remote_actor, list_id=said["list_id"])
        .exclude(note_id=note_id)
        .first()
    )
    if rival is not None and rival.updated >= said["updated"]:
        _forget_carriers(remote_actor, note_id)
        if row is not None:
            row.delete()
        return SUPERSEDED
    if rival is not None:
        # Its Delete may never come.
        _forget_carriers(remote_actor, rival.note_id)
        rival.delete()
    if row is None and rival is None and _no_room_for_a_list(remote_actor):
        raise _TooMany
    entries = said.pop("entries")
    row = row or FediRemoteList(remote_actor=remote_actor)
    for field, value in said.items():
        setattr(row, field, value)
    if entries is not None:
        row.items_updated = row.updated
    elif row.items_url:
        row.items_tries = 0
    row.save()
    if entries is not None:
        row.items_capped = replace_items(row, entries)
        row.save(update_fields=["items_capped"])
    _schedule(row)
    return row


def _no_room_for_a_list(remote_actor: FediRemoteActor) -> bool:
    if FediRemoteList.objects.filter(remote_actor=remote_actor).count() >= REMOTE_LISTS_PER_ACTOR:
        return True
    site = on_site(site_of(remote_actor.server))
    return FediRemoteList.objects.filter(site).count() >= REMOTE_LISTS_PER_SITE


@transaction.atomic
def keep_carrier(
    remote_actor: FediRemoteActor,
    ap_id: str,
    payload: dict,
    kept: FediRemoteList | None,
) -> tuple[FediRemoteActivity | None, bool]:
    """Keep ``payload`` as the one post of the list it carries, its boosts on it.

    Every edit of a list arrives under an activity of its own, and one of ours
    carries its titles inline: kept side by side, they would hold every version
    of the list for as long as its author is followed. An edit takes over the
    row of the post already held rather than one of its own, because that row's
    id is the post's address here, which links and bookmarks already name.

    ``kept`` is the list as this post left it, or ``None`` for a post that
    changed nothing of it, which is kept only while no other post carries the
    list. Posts of one list stored at once take their turns on its row, and one
    a later post has moved the list past since is not kept. Returns the post
    kept, or ``None``, and whether ``ap_id`` is new here.
    """
    note_id = note_id_of(payload)
    row = (
        FediRemoteList.objects.select_for_update()
        .filter(remote_actor=remote_actor, note_id=note_id)
        .first()
    )
    if row is None or (kept is not None and _state_of(row) != _state_of(kept)):
        return None, False
    carriers = list(
        FediRemoteActivity.objects.select_for_update()
        .filter(remote_actor=remote_actor, object_id=note_id)
        .order_by("pk")
    )
    new = not FediRemoteActivity.objects.filter(ap_id=ap_id).exists()
    if not carriers:
        activity, _ = FediRemoteActivity.objects.update_or_create(
            ap_id=ap_id,
            defaults={
                "remote_actor": remote_actor,
                "type": payload.get("type", "Create"),
                "payload": payload,
            },
        )
        return activity, new
    if kept is None:
        return None, False
    held, *others = carriers
    FediBoost.objects.filter(activity__in=others).update(activity=held)
    FediRemoteActivity.objects.filter(
        Q(pk__in=[other.pk for other in others]) | Q(ap_id=ap_id)
    ).exclude(pk=held.pk).delete()
    held.ap_id, held.type, held.payload = ap_id, payload.get("type", "Create"), payload
    held.save()
    return held, new


def _state_of(row: FediRemoteList) -> tuple:
    return row.updated, row.audience, row.listed, row.addressees


def _walk_behind(row: FediRemoteList) -> bool:
    """Whether the titles held of ``row`` are older than its pages, or none were read."""
    return bool(row.items_url and (row.items_updated is None or row.items_updated < row.updated))


def walk_owed(row: FediRemoteList) -> bool:
    """Whether the titles of ``row`` are still to be read off its pages."""
    return _walk_behind(row) and row.items_tries < REMOTE_LIST_READ_TRIES


def walk_given_up(row: FediRemoteList) -> bool:
    """Whether the pages of ``row`` could not be read, every try spent."""
    return _walk_behind(row) and row.items_tries >= REMOTE_LIST_READ_TRIES


def titles_owed(row: FediRemoteList) -> bool:
    """Whether a read of ``row`` has anything to do: a walk, or a title to look up."""
    return walk_owed(row) or pending_items(row).exists()


def pending_items(row: FediRemoteList) -> QuerySet[FediRemoteListItem]:
    """Return the items of ``row`` that name no work yet and may still be looked up."""
    return _pending(list_id=row.pk)


def _pending(**where) -> QuerySet[FediRemoteListItem]:
    return FediRemoteListItem.objects.filter(
        movie__isnull=True, show__isnull=True, unmatched="", **where
    )


def owing_titles(lists: QuerySet[FediRemoteList]) -> QuerySet[FediRemoteList]:
    """Narrow ``lists`` to those :func:`titles_owed` holds for, in the database."""
    walk_owed_here = (
        ~Q(items_url="")
        & (Q(items_updated__isnull=True) | Q(items_updated__lt=F("updated")))
        & Q(items_tries__lt=REMOTE_LIST_READ_TRIES)
    )
    return lists.filter(walk_owed_here | Exists(_pending(list_id=OuterRef("pk"))))


def _schedule(row: FediRemoteList) -> None:
    """Have the titles read a minute from now, unless a read is already set or running."""
    if titles_owed(row):
        schedule_reads(FediRemoteList.objects.filter(pk=row.pk))


def schedule_reads(lists: QuerySet[FediRemoteList]) -> int:
    """Have ``lists`` read a minute from now, but those whose read is already set or running.

    For what makes titles owed again without the list changing: a film or a
    series leaving the catalogue, a server no longer suspended. A read with
    nothing to do costs a query and sets nothing more.
    """
    return lists.update(read_after=Coalesce("read_after", timezone.now() + READ_DELAY))


def replace_items(row: FediRemoteList, entries: list) -> bool:
    """Make ``entries`` the titles of ``row``, keeping what was already worked out of each.

    An address already resolved is never resolved again: its film or series,
    or why it has none, comes across from the item it was on before. Says
    whether a cap left titles out.
    """
    others = FediRemoteListItem.objects.exclude(list=row)
    site = on_site(site_of(row.remote_actor.server), "list__remote_actor__server")
    room = min(
        REMOTE_LIST_ITEMS_PER_ACTOR
        - others.filter(list__remote_actor_id=row.remote_actor_id).count(),
        REMOTE_LIST_ITEMS_PER_SITE - others.filter(site).count(),
    )
    kept: dict[str, dict] = {}
    capped = False
    for entry in entries:
        if len(kept) >= min(REMOTE_LIST_MAX_ITEMS, room):
            capped = True
            break
        if not isinstance(entry, dict) or entry.get("type") != SHELF_ITEM_TYPE:
            continue
        work_url = entry.get("withRegardTo")
        if not isinstance(work_url, str) or len(work_url) > NOTE_ID_MAX:
            continue
        if not work_url.startswith("https://") or _READ_TWO_WAYS.search(work_url):
            continue
        try:
            key = normalize_ap_id(work_url)
        except ValueError:
            continue
        kept.setdefault(
            key, {"work_url": work_url, "note": plain_text(entry.get("commentText"), NOTE_MAX)}
        )
    known = {
        normalize_ap_id(item.work_url): item for item in FediRemoteListItem.objects.filter(list=row)
    }
    FediRemoteListItem.objects.filter(list=row).delete()
    items = []
    for position, (key, entry) in enumerate(kept.items()):
        item = FediRemoteListItem(list=row, position=position, **entry)
        before = known.get(key)
        if before is not None:
            item.movie_id, item.show_id = before.movie_id, before.show_id
            item.unmatched, item.tries = before.unmatched, before.tries
        items.append(item)
    FediRemoteListItem.objects.bulk_create(items)
    return capped


def followed_here(author_ids: Iterable[str]) -> set[str]:
    """Return those of ``author_ids`` somebody here follows, however the follow spells them."""
    author_ids = set(author_ids)
    spellings = {spelling for author in author_ids for spelling in actor_spellings(author)}
    held = set(
        FediFollowing.objects.filter(
            remote_actor_id__in=spellings, state=FediFollowing.ACCEPTED
        ).values_list("remote_actor_id", flat=True)
    )
    return {author for author in author_ids if actor_spellings(author) & held}


@transaction.atomic
def forget_carried_list(row: FediRemoteList) -> None:
    """Forget a peer's list and every post of it held, its server having said the post is gone."""
    FediRemoteActivity.objects.filter(
        remote_actor_id=row.remote_actor_id, object_id=row.note_id
    ).delete()
    row.delete()
    log_evt("remote.list.gone", remote_actor=row.remote_actor_id, note_id=row.note_id)


def forget_remote_list(remote_actor_id: str, note_id: str) -> int:
    """Forget the list a post carried, when its author takes the post down or empties it of one."""
    if not note_id:
        return 0
    _, by_model = FediRemoteList.objects.filter(
        remote_actor_id__in=actor_spellings(remote_actor_id), note_id=normalize_ap_id(note_id)
    ).delete()
    removed = by_model.get("fedi.FediRemoteList", 0)
    if removed:
        log_evt("remote.list.forgotten", remote_actor=remote_actor_id, note_id=note_id)
    return removed
