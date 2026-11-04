"""Every write to a list: making one, what goes on it, its order, who shares it.

Every write takes the list row's lock before it touches the list's entries: one
order everywhere. Two writers taking them the other way round deadlock on
PostgreSQL, one holding an entry and waiting for the list, the other holding the
list and waiting for the entry.
"""

from datetime import timedelta

from django.db import transaction
from django.db.models import Max
from django.utils import timezone

from movies.models import Movie

from .models import List, ListEntry, ListMember, Role
from .selectors import blocked_between


class ListError(Exception):
    """A change the list cannot take, said in words a page can show."""


CLOCK_TICK = timedelta(microseconds=1)


def _locked(list_id: int) -> List | None:
    """Return the list row, locked until the transaction ends.

    Nothing is joined to it. On PostgreSQL a FOR UPDATE that waits re-reads the row it
    locks but not the rows joined to it, so a joined row could be one another writer
    has just replaced. What hangs off the row is read afterwards, each in a statement
    of its own, which sees what was committed when it runs.
    """
    return List.objects.select_for_update().filter(pk=list_id).first()


def _locked_holding(**work) -> list[List]:
    """Lock, in id order, every list a work is on."""
    on = ListEntry.objects.filter(**work).values("list_id")
    return list(List.objects.select_for_update().filter(pk__in=on).order_by("pk"))


def _changed(locked: List) -> None:
    """Move the clock of what a locked list says, never backwards."""
    # A peer drops an envelope whose updated is not later than the copy it holds
    # (NeoDB, List.update_by_ap_envelope), whatever this server's clock did meanwhile.
    moment = max(timezone.now(), locked.updated_at + CLOCK_TICK)
    List.objects.filter(pk=locked.pk).update(updated_at=moment)
    locked.updated_at = moment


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

    An editor's form carries no visibility, so leaving it out is how the view
    keeps that decision with the owner. What was there is read from the locked
    row, never from ``lst``: a bound form has already written the posted values
    onto its instance, so ``lst`` would always look unchanged.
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
        _changed(locked)
    return locked


def _work_field(work) -> str:
    return "movie" if isinstance(work, Movie) else "show"


@transaction.atomic
def entry_add(*, lst: List, work, by) -> tuple[ListEntry, bool]:
    """Put ``work`` at the end of ``lst``, or return the entry already holding it.

    The list row is locked so two people adding at once each get their own
    place at the end rather than the same one.
    """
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
    """Swap ``entry`` with its neighbour, numbering the whole run afresh; return its place.

    Renumbering rather than swapping two numbers: positions are not unique, and
    entries that arrived together, or through a merge of two films, can share
    one, which would make a plain swap move nothing.

    Raises ``List.DoesNotExist`` or ``ListEntry.DoesNotExist`` when somebody else
    deleted the list, or took the entry off it, since the page was read.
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
def member_share(*, lst: List, user, role: str) -> tuple[ListMember, bool]:
    """Give ``user`` a place on ``lst`` with ``role``, or change the one they have.

    Raises ``List.DoesNotExist`` when the list was deleted since the page read it.
    """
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


def list_delete(*, lst: List) -> None:
    lst.delete()


@transaction.atomic
def entries_follow_merged_movie(*, keep: Movie, drop: Movie) -> None:
    """Move every entry naming ``drop`` onto ``keep``, once per list.

    A list that held both keeps the entry it already had for ``keep``, and takes
    the other's note when its own had none.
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
