"""What the member decides on an open import: ticks, titles left out, and the end of it.

Only an import waiting on the member takes a decision; one being written or finished refuses.
"""

from __future__ import annotations

from django.db import transaction
from django.utils import timezone
from django.utils.translation import gettext as _

from imports.models import ImportItem, ImportJob
from imports.own_lists import write_lists
from imports.services import settled, unwritten

# Rows drawn with a box to tick.
TICKABLE = (ImportItem.MATCHED, ImportItem.DOUBTFUL)


def is_open(job) -> bool:
    """Whether the job waits on the member, so their decisions can be taken."""
    return job.state == ImportJob.REVIEW


def keep_ticked(job, kept: set[int], shown: set[int] | None = None) -> None:
    """Store which of the rows ``shown`` (all when ``None``) the member has ticked.

    An unticked box sends nothing. A tick arriving after the import was finished changes nothing.
    """
    rows = job.items.filter(state__in=TICKABLE, job__state=ImportJob.REVIEW)
    if shown is not None:
        rows = rows.filter(pk__in=shown)
    rows.filter(pk__in=kept).update(selected=True)
    rows.exclude(pk__in=kept).update(selected=False)


def start_writing(job) -> bool:
    """Set the job to write what is ticked and not yet written; ``False`` if there is none.

    Claimed in one update, so a form sent twice queues one run.
    """
    part = unwritten(job).count()
    if not part:
        return False
    claimed = ImportJob.objects.filter(pk=job.pk, state=ImportJob.REVIEW).update(
        state=ImportJob.APPLYING, writing=part, last_error="", updated_at=timezone.now()
    )
    return bool(claimed)


@transaction.atomic
def finish(job) -> bool:
    """End the import; ``False`` if it was not open.

    What is not written stays as it was found: the next import carries only the member's own
    decisions, a title left out or picked by hand.
    """
    finished = ImportJob.objects.filter(pk=job.pk, state=ImportJob.REVIEW).update(
        state=ImportJob.DONE, updated_at=timezone.now()
    )
    if not finished:
        return False
    # A part whose lists were not filled, its run cut short, fills them now.
    write_lists(job)
    return True


@transaction.atomic
def leave_out(item) -> tuple[bool, bool]:
    """Leave a row out, and end the import once nothing else waits on the member.

    Returns whether the row was left out, and whether that ended the import.
    """
    # Held so two pages leaving out the last two rows cannot both miss the end, and read again:
    # a part being written ends the import itself.
    job = ImportJob.objects.select_for_update().filter(pk=item.job_id).first()
    if job is None or not is_open(job):
        return False, False
    left = ImportItem.objects.filter(pk=item.pk, state__in=ImportItem.PENDING).update(
        state=ImportItem.LEFT_OUT, selected=False, updated_at=timezone.now()
    )
    if not left:
        return False, False
    return True, settled(job) and finish(job)


def take_back(item) -> bool:
    """Put a row left out back among those to check, unticked; ``False`` if it was not out."""
    if item.state != ImportItem.LEFT_OUT:
        return False
    item.state = ImportItem.DOUBTFUL if item.subject is not None else ImportItem.UNMATCHED
    item.selected = False
    # A row with no word on it reads as never looked up, and a scan would look it up again.
    if not item.note and item.subject is None:
        item.note = _("Nothing here answers to this title.")
    item.save(update_fields=["state", "selected", "note", "updated_at"])
    return True
