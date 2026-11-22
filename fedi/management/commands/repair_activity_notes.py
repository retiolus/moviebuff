"""Fill in the note an activity is about, wherever it is missing.

Repair path for a database that skipped migration ``0022``; writes only rows missing it.
"""

from django.core.management.base import BaseCommand

from fedi.cards import note_action
from fedi.models import FediActivity, FediRemoteActivity, note_id_of

BATCH = 500


class Command(BaseCommand):
    help = "Fill object_id (and, for remote activities, action) where they are empty"

    def add_arguments(self, parser):
        parser.add_argument(
            "--dry-run",
            action="store_true",
            help="Say what is missing without writing anything",
        )

    def handle(self, *args, **opts):
        total_written = 0
        for model, columns in (
            (FediActivity, ["object_id"]),
            (FediRemoteActivity, ["object_id", "action"]),
        ):
            written = self.repair(model, columns, dry_run=opts["dry_run"])
            total_written += written
        if opts["dry_run"]:
            self.stdout.write(f"{total_written} rows would be filled")
        elif total_written:
            self.stdout.write(
                self.style.SUCCESS(f"{total_written} rows filled; the feeds can see them again")
            )
        else:
            self.stdout.write("Nothing to repair — every activity already names its note.")

    def repair(self, model, columns, *, dry_run: bool) -> int:
        name = model.__name__
        total = model.objects.count()
        # A row carrying a Note with no recorded note; rows with no object belong to no feed and
        # stay.
        blank = model.objects.filter(object_id="", payload__object__type="Note")
        missing = blank.count()
        self.stdout.write(f"{name}: {total} rows, {missing} with no note recorded")
        if dry_run or not missing:
            return missing

        written = 0
        pending = []
        for row in blank.only("id", "payload").iterator(chunk_size=BATCH):
            row.object_id = note_id_of(row.payload)
            if "action" in columns:
                obj = row.payload.get("object") if isinstance(row.payload, dict) else None
                row.action = note_action(obj) if isinstance(obj, dict) else ""
            pending.append(row)
            if len(pending) >= BATCH:
                model.objects.bulk_update(pending, columns)
                written += len(pending)
                pending = []
        if pending:
            model.objects.bulk_update(pending, columns)
            written += len(pending)
        return written
