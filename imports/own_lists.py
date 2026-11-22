"""Make the member's own lists out of an import, once their titles are written.

Complete, never replace; a private list must not complete a public one of the same name.
"""

from __future__ import annotations

import logging

from django.db import transaction
from django.utils.translation import gettext as _

from imports.models import ImportItem
from lists.models import (
    DESCRIPTION_MAX_LENGTH,
    NOTE_MAX_LENGTH,
    TITLE_MAX_LENGTH,
    List,
    Visibility,
)
from lists.services import entry_add, entry_set_note, list_create

logger = logging.getLogger(__name__)


def write_lists(job) -> None:
    """Make or complete every list the job carries, and note on it which one it became."""
    drafts = job.lists or []
    if not drafts:
        return
    places = _places(job)
    # Two lists under one name in the file stay two: never complete a list this import just made.
    made_here = {draft["list"] for draft in drafts if draft.get("list")}
    for draft in drafts:
        if draft.get("list") or not places.get(draft["ref"]):
            continue
        try:
            made = _write_list(job.user, draft, places[draft["ref"]], made_here)
        except Exception:
            # One list that fails must not stop the import finishing or the lists after it.
            logger.exception("imports.list.failed job=%s list=%s", job.pk, draft["ref"])
            continue
        draft["list"] = made.pk
        draft["added"] = len(places[draft["ref"]])
        made_here.add(made.pk)
    job.lists = drafts
    job.save(update_fields=["lists", "updated_at"])


def _places(job) -> dict[str, list]:
    """Return what each list holds among the items kept, as ``(place, note, work)``; a series is
    listed whole, never one season.
    """
    places: dict[str, list] = {}
    rows = (
        job.items.filter(selected=True)
        .exclude(lists=[])
        .exclude(state=ImportItem.FAILED)
        .select_related("movie", "show")
    )
    for item in rows:
        work = item.movie or item.show
        if work is None or item.season_id:
            continue
        for ref, rank, note in item.lists:
            places.setdefault(str(ref), []).append((rank, note, work))
    return places


@transaction.atomic
def _write_list(user, draft, places, made_here) -> List:
    made = _own_list(user, draft, made_here)
    for _rank, note, work in sorted(places, key=lambda place: place[0]):
        entry, created = entry_add(lst=made, work=work, by=user)
        if created and note:
            entry_set_note(entry=entry, note=note[:NOTE_MAX_LENGTH])
    return made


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
