"""Make the member's own lists out of an import, as each batch of its titles is written.

Complete, never replace; a private list must not complete a public one of the same name.
"""

from __future__ import annotations

import logging

from django.db import transaction
from django.utils.translation import gettext as _

from imports.models import ImportItem, ImportJob
from lists.models import (
    DESCRIPTION_MAX_LENGTH,
    NOTE_MAX_LENGTH,
    TITLE_MAX_LENGTH,
    List,
    Visibility,
)
from lists.services import entries_in_order, entry_add, entry_set_note, list_create

logger = logging.getLogger(__name__)


@transaction.atomic
def write_lists(job) -> None:
    """Add the titles written since last time to the lists the job carries, making each the first
    time; note on each draft which list it became.
    """
    # Held: two runs of one import, ending together, would make each list twice.
    job.lists = ImportJob.objects.select_for_update().values_list("lists", flat=True).get(pk=job.pk)
    drafts = job.lists or []
    if not drafts:
        return
    rows = list(_unlisted(job))
    places = _places(rows)
    # Earlier parts too: each part's titles take their rank among all those already written.
    ranked = _places(_written(job))
    # Two lists under one name in the file stay two: never complete a list this import just made.
    made_here = {draft["list"] for draft in drafts if draft.get("list")}
    for draft in drafts:
        found = places.get(draft["ref"])
        if not found:
            continue
        try:
            made = _write_list(job.user, draft, found, made_here, ranked[draft["ref"]])
        except Exception:
            # One list that fails must not stop the import finishing or the lists after it.
            logger.exception("imports.list.failed job=%s list=%s", job.pk, draft["ref"])
            continue
        if made is None:
            continue
        draft["list"] = made.pk
        draft["added"] = draft.get("added", 0) + len(found)
        made_here.add(made.pk)
    job.lists = drafts
    job.save(update_fields=["lists", "updated_at"])
    ImportItem.objects.filter(pk__in=[item.pk for item in rows]).update(listed=True)


def _unlisted(job):
    """The rows written since the lists were last filled that are on any of them."""
    return _written(job).filter(listed=False)


def _written(job):
    return (
        job.items.filter(selected=True, state__in=ImportItem.WRITTEN)
        .exclude(lists=[])
        .select_related("movie", "show")
    )


def _places(rows) -> dict[str, list]:
    """Return what each list holds among ``rows``, as ``(place, note, work)``; a series is listed
    whole, never one season.
    """
    places: dict[str, list] = {}
    for item in rows:
        work = item.movie or item.show
        if work is None or item.season_id:
            continue
        for ref, rank, note in item.lists:
            places.setdefault(str(ref), []).append((rank, note, work))
    return places


@transaction.atomic
def _write_list(user, draft, places, made_here, ranked) -> List | None:
    """Add ``places`` to the draft's list, made if need be, in the order of all ``ranked``;
    ``None`` if the member deleted it.
    """
    if draft.get("list"):
        made = List.objects.filter(owner=user, pk=draft["list"]).first()
        if made is None:
            return None
    else:
        made = _own_list(user, draft, made_here)
    for _rank, note, work in sorted(places, key=_rank_of):
        entry, created = entry_add(lst=made, work=work, by=user)
        if created and note:
            entry_set_note(entry=entry, note=note[:NOTE_MAX_LENGTH])
    entries_in_order(lst=made, works=[work for _rank, _note, work in sorted(ranked, key=_rank_of)])
    return made


def _rank_of(place) -> int:
    return place[0]


def _own_list(user, draft, made_here) -> List:
    title = (draft.get("title") or "").strip()[:TITLE_MAX_LENGTH] or _("Imported list")
    visibility = draft.get("visibility") or Visibility.PRIVATE
    held = (
        List.objects.filter(owner=user, title__iexact=title, visibility=visibility)
        .exclude(pk__in=made_here)
        .first()
    )
    if held is not None:
        return held
    return list_create(
        owner=user,
        title=title,
        description=(draft.get("description") or "")[:DESCRIPTION_MAX_LENGTH],
        visibility=visibility,
    )
