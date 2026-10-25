"""Every write to a list: making one, what goes on it, its order, who shares it."""

from django.db import transaction
from django.db.models import Max

from movies.models import Movie

from .models import List, ListEntry, ListMember, Role
from .selectors import blocked_between


class ListError(Exception):
    """A change the list cannot take, said in words a page can show."""


def list_create(*, owner, title: str, description: str = "", visibility: str) -> List:
    lst = List(owner=owner, title=title, description=description, visibility=visibility)
    lst.full_clean()
    lst.save()
    return lst


def list_update(*, lst: List, title: str, description: str, visibility: str | None = None) -> List:
    """Rename and redescribe ``lst``; change who reads it only when ``visibility`` is given.

    An editor's form carries no visibility, so leaving it out is how the view
    keeps that decision with the owner.
    """
    lst.title = title
    lst.description = description
    if visibility is not None:
        lst.visibility = visibility
    lst.full_clean()
    lst.save()
    return lst


def _work_field(work) -> str:
    return "movie" if isinstance(work, Movie) else "show"


@transaction.atomic
def entry_add(*, lst: List, work, by) -> tuple[ListEntry, bool]:
    """Put ``work`` at the end of ``lst``, or return the entry already holding it.

    The list row is locked so two people adding at once each get their own
    place at the end rather than the same one.
    """
    List.objects.select_for_update().filter(pk=lst.pk).first()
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
    List.objects.filter(pk=lst.pk).update(updated_at=entry.added_at)
    return entry, True


def entry_remove(*, entry: ListEntry) -> None:
    entry.delete()


def entry_set_note(*, entry: ListEntry, note: str) -> ListEntry:
    entry.note = note.strip()
    entry.full_clean()
    entry.save(update_fields=["note"])
    return entry


UP = "up"
DOWN = "down"


@transaction.atomic
def entry_move(*, entry: ListEntry, direction: str) -> None:
    """Swap ``entry`` with its neighbour, numbering the whole run afresh.

    Renumbering rather than swapping two numbers: positions are not unique, and
    entries that arrived together, or through a merge of two films, can share
    one, which would make a plain swap move nothing.
    """
    if direction not in (UP, DOWN):
        return
    List.objects.select_for_update().filter(pk=entry.list_id).first()
    run = list(ListEntry.objects.filter(list_id=entry.list_id).order_by("position", "pk"))
    at = next(i for i, row in enumerate(run) if row.pk == entry.pk)
    to = at - 1 if direction == UP else at + 1
    if not 0 <= to < len(run):
        return
    run[at], run[to] = run[to], run[at]
    for position, row in enumerate(run):
        row.position = position
    ListEntry.objects.bulk_update(run, ["position"])


def member_share(*, lst: List, user, role: str) -> tuple[ListMember, bool]:
    """Give ``user`` a place on ``lst`` with ``role``, or change the one they have."""
    if user.pk == lst.owner_id:
        raise ListError("owner")
    if role not in Role.values:
        raise ListError("role")
    if blocked_between(user, lst.owner):
        raise ListError("blocked")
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
