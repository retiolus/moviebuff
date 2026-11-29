"""Every write to a list: its creation, entries, order, sharing and post.

Take the list row's lock before its entries or post, everywhere: the reverse order deadlocks.
"""

from datetime import datetime, timedelta

from django.conf import settings
from django.db import transaction
from django.db.models import Max
from django.utils import timezone

from fedi.services.list_notes import withdraw_list_note, write_list_note
from movies.models import Movie
from users.selectors_restrictions import is_held_back

from .models import List, ListEntry, ListMember, Role
from .selectors import blocked_between, list_header, listed_works


class ListError(Exception):
    """A change the list cannot take, said in words a page can show."""


CLOCK_TICK = timedelta(microseconds=1)


def _locked(list_id: int) -> List | None:
    """Return the list row, locked until the transaction ends, with nothing joined.

    A waiting FOR UPDATE does not re-read joined rows, so they could be stale.
    """
    return List.objects.select_for_update().filter(pk=list_id).first()


def _locked_holding(**work) -> list[List]:
    """Lock, in id order, every list a work is on."""
    on = ListEntry.objects.filter(**work).values("list_id")
    return list(List.objects.select_for_update().filter(pk__in=on).order_by("pk"))


def hold_lists_of(owner) -> None:
    """Lock every list of ``owner`` in id order, so nothing publishes one while the account is
    erased.
    """
    list(List.objects.select_for_update().filter(owner=owner).order_by("pk").values_list("pk"))


def _changed(locked: List) -> None:
    """Move the clock of what a locked list says, never backwards."""
    # A peer drops an envelope not later than its copy (NeoDB ``update_by_ap_envelope``), whatever
    # this clock did.
    moment = max(timezone.now(), locked.updated_at + CLOCK_TICK)
    List.objects.filter(pk=locked.pk).update(updated_at=moment, news=True)
    locked.updated_at = moment
    locked.news = True


@transaction.atomic
def list_create(
    *, owner, title: str, description: str = "", visibility: str, first_work=None, by=None
) -> List:
    """Make a list, with ``first_work`` already on it when one is given."""
    lst = List(owner=owner, title=title, description=description, visibility=visibility)
    lst.full_clean()
    lst.save()
    if first_work is not None:
        entry_add(lst=lst, work=first_work, by=by)
    locked = _locked(lst.pk)
    _changed(locked)
    lst.updated_at = locked.updated_at
    return lst


@transaction.atomic
def list_update(*, lst: List, title: str, description: str, visibility: str | None = None) -> List:
    """Rename and redescribe ``lst``; change who reads it only when ``visibility`` is given.

    Compare against the locked row, never ``lst``: a bound form already wrote onto it.
    """
    locked = _locked(lst.pk)
    if locked is None:
        raise List.DoesNotExist
    said = (locked.title, locked.description, locked.visibility)
    locked.title = title
    locked.description = description
    if visibility is not None:
        locked.visibility = visibility
    locked.full_clean()
    if (locked.title, locked.description, locked.visibility) != said:
        locked.save(update_fields=["title", "description", "visibility"])
        if locked.visibility != said[2]:
            _readdressed(locked)
        _changed(locked)
    return locked


def _readdressed(locked: List) -> None:
    """Withdraw the post of a locked list whose readers changed, without waiting for the sweep.

    A post keeps its addressing for life; waiting would leave removed readers an audience.
    """
    act = locked.activity
    if act is not None and act.deleted_at is None:
        withdraw_list_note(owner=locked.owner, activity=act, note_uuid=locked.fedi_note_uuid)
    List.objects.filter(pk=locked.pk).update(activity=None, fedi_note_uuid=None)
    locked.activity = None
    locked.fedi_note_uuid = None


def _work_field(work) -> str:
    return "movie" if isinstance(work, Movie) else "show"


@transaction.atomic
def entry_add(*, lst: List, work, by) -> tuple[ListEntry, bool]:
    """Put ``work`` at the end of ``lst``, or return the entry already holding it."""
    locked = _locked(lst.pk)
    if locked is None:
        raise List.DoesNotExist
    field = _work_field(work)
    existing = lst.entries.filter(**{field: work}).first()
    if existing is not None:
        return existing, False
    last = lst.entries.aggregate(last=Max("position"))["last"]
    entry = ListEntry(
        list=lst, added_by=by, position=0 if last is None else last + 1, **{field: work}
    )
    entry.full_clean()
    entry.save()
    _changed(locked)
    return entry, True


@transaction.atomic
def entry_remove(*, entry: ListEntry) -> None:
    locked = _locked(entry.list_id)
    removed, _ = entry.delete()
    if locked is not None and removed:
        _changed(locked)


@transaction.atomic
def entry_set_note(*, entry: ListEntry, note: str) -> ListEntry:
    locked = _locked(entry.list_id)
    current = ListEntry.objects.filter(pk=entry.pk).first()
    note = note.strip()
    if locked is None or current is None or current.note == note:
        return current or entry
    current.note = note
    current.full_clean()
    current.save(update_fields=["note"])
    _changed(locked)
    return current


UP = "up"
DOWN = "down"


@transaction.atomic
def entry_move(*, entry: ListEntry, direction: str) -> int:
    """Swap ``entry`` with its neighbour, renumbering the whole run; return its place.

    Positions are not unique (arrivals together, film merges), so a plain swap could move nothing.
    """
    locked = _locked(entry.list_id)
    if locked is None:
        raise List.DoesNotExist
    run = list(ListEntry.objects.filter(list_id=entry.list_id).order_by("position", "pk"))
    at = next((i for i, row in enumerate(run) if row.pk == entry.pk), None)
    if at is None:
        raise ListEntry.DoesNotExist
    to = {UP: at - 1, DOWN: at + 1}.get(direction, at)
    if to == at or not 0 <= to < len(run):
        return run[at].position
    run[at], run[to] = run[to], run[at]
    for position, row in enumerate(run):
        row.position = position
    ListEntry.objects.bulk_update(run, ["position"])
    _changed(locked)
    return to


@transaction.atomic
def entries_in_order(*, lst: List, works: list) -> None:
    """Put the entries of ``works`` in that order, in the places they already take."""
    locked = _locked(lst.pk)
    if locked is None:
        raise List.DoesNotExist
    run = list(ListEntry.objects.filter(list_id=lst.pk).order_by("position", "pk"))
    held = {(_work_field(work), work.pk): rank for rank, work in enumerate(works)}

    def key(entry):
        return ("movie", entry.movie_id) if entry.movie_id else ("show", entry.show_id)

    slots = [at for at, entry in enumerate(run) if key(entry) in held]
    ranked = sorted((run[at] for at in slots), key=lambda entry: held[key(entry)])
    if [run[at] for at in slots] == ranked:
        return
    for at, entry in zip(slots, ranked, strict=True):
        run[at] = entry
    for position, entry in enumerate(run):
        entry.position = position
    ListEntry.objects.bulk_update(run, ["position"])
    _changed(locked)


@transaction.atomic
def member_share(*, lst: List, user, role: str) -> tuple[ListMember, bool]:
    """Give ``user`` a place on ``lst`` with ``role``, or change the one they have."""
    if user.pk == lst.owner_id:
        raise ListError("owner")
    if role not in Role.values:
        raise ListError("role")
    if blocked_between(user, lst.owner):
        raise ListError("blocked")
    if _locked(lst.pk) is None:
        raise List.DoesNotExist
    member, created = ListMember.objects.update_or_create(
        list=lst, user=user, defaults={"role": role}
    )
    return member, created


def member_remove(*, member: ListMember) -> None:
    member.delete()


@transaction.atomic
def list_delete(*, lst: List) -> None:
    """Delete ``lst`` and withdraw its post, read from the locked row: a publication may have
    replaced it.
    """
    locked = _locked(lst.pk)
    if locked is None:
        return
    act = locked.activity
    if act is not None and act.deleted_at is None:
        withdraw_list_note(owner=locked.owner, activity=act, note_uuid=locked.fedi_note_uuid)
    locked.delete()


@transaction.atomic
def entries_follow_merged_movie(*, keep: Movie, drop: Movie) -> None:
    """Move every entry naming ``drop`` onto ``keep``, once per list.

    A list holding both keeps its entry for ``keep`` and takes the other's note if it had none.
    """
    holding = _locked_holding(movie=drop)
    for entry in ListEntry.objects.filter(movie=drop).select_for_update():
        kept = ListEntry.objects.filter(list_id=entry.list_id, movie=keep).first()
        if kept is None:
            entry.movie = keep
            entry.save(update_fields=["movie"])
            continue
        if entry.note and not kept.note:
            kept.note = entry.note
            kept.save(update_fields=["note"])
        entry.delete()
    for lst in holding:
        _changed(lst)


@transaction.atomic
def work_leaves_its_lists(**work) -> None:
    """Move the clock of every list a work is on, as the catalogue lets go of the work."""
    for lst in _locked_holding(**work):
        _changed(lst)


QUIET = timedelta(seconds=50)
PUBLISHED, UNCHANGED, CHANGING, GONE, OFF, NO_IDENTITY = (
    "published",
    "unchanged",
    "changing",
    "gone",
    "off",
    "no identity",
)


@transaction.atomic
def list_publish(*, list_id: int, now: datetime) -> str:
    """Write the post ``list_id`` is published in, once nothing has changed for ``QUIET``.

    Idempotent: reads the list as it stands. A list predating federation is written as a record.
    """
    lst = _locked(list_id)
    if lst is None:
        return GONE
    if not settings.ACTIVITYPUB_ENABLED:
        return OFF
    owner = lst.owner
    if not owner.is_active or is_held_back(owner.pk):
        return OFF
    if getattr(owner, "fediactor", None) is None:
        return NO_IDENTITY
    if lst.note_updated_at is not None and lst.updated_at <= lst.note_updated_at:
        return UNCHANGED
    if now - lst.updated_at < QUIET:
        return CHANGING
    activity, note_uuid = write_list_note(
        owner=owner,
        header=list_header(lst),
        works=listed_works(lst),
        activity=lst.activity,
        note_uuid=lst.fedi_note_uuid,
        announce=lst.note_updated_at is not None or lst.news,
    )
    List.objects.filter(pk=lst.pk).update(
        activity=activity, fedi_note_uuid=note_uuid, note_updated_at=lst.updated_at
    )
    return PUBLISHED
