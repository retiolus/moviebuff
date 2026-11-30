"""Give the notes that lack their ``replies`` collection one.

Writes only a missing ``replies`` address, at its served address; safe to run again.
"""

from django.core.management.base import BaseCommand

from fedi.models import FediActivity
from fedi.services.note_collections import local_note_uuid, note_collections

BATCH = 500


class Command(BaseCommand):
    help = "Name the likes, shares and replies collections on notes that do not"

    def add_arguments(self, parser):
        parser.add_argument(
            "--dry-run",
            action="store_true",
            help="Say what is missing without writing anything",
        )

    def handle(self, *args, **opts):
        notes = FediActivity.objects.filter(payload__object__type="Note")
        total = notes.count()
        missing = written = 0
        pending = []
        for row in notes.only("id", "payload").iterator(chunk_size=BATCH):
            if not _complete(row.payload.get("object")):
                continue
            missing += 1
            if opts["dry_run"]:
                continue
            pending.append(row)
            if len(pending) >= BATCH:
                written += _write(pending)
                pending = []
        if pending:
            written += _write(pending)

        self.stdout.write(f"{total} notes, {missing} naming fewer than three collections")
        if opts["dry_run"]:
            self.stdout.write(f"{missing} notes would be repaired")
        elif written:
            self.stdout.write(
                self.style.SUCCESS(f"{written} notes repaired; their threads can be found again")
            )
        else:
            self.stdout.write("Nothing to repair — every note already names all three.")


def _complete(note) -> bool:
    """Add the collections a note does not name. Returns whether any were added.

    A named address stays as it is: a peer may have followed it.
    """
    if not isinstance(note, dict) or {"likes", "shares", "replies"} <= note.keys():
        return False
    note_uuid = local_note_uuid(note.get("id"))
    if note_uuid is None:
        return False
    for name, collection in note_collections(note_uuid, note).items():
        note.setdefault(name, collection)
    return True


def _write(rows) -> int:
    """Store a batch of repaired notes, payload and nothing else."""
    FediActivity.objects.bulk_update(rows, ["payload"])
    return len(rows)
