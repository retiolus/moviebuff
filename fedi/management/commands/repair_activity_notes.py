"""Fill in the note an activity is about, wherever it is missing.

Migration ``0022`` establishes this for everything already stored, and every
activity written since settles it as it arrives. This is the repair path for a
database where neither happened — a deployment that took the columns before the
migration that fills them, say — because the symptom is quiet: a feed shows one
card per note, an activity that names no note is no note, and the page goes
blank rather than wrong.

Safe to run at any time. It only writes rows that are missing something, and
reads the answer out of the payload that was already there.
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
                self.style.SUCCESS(
                    f"{total_written} rows filled; the feeds can see them again"
                )
            )
        else:
            self.stdout.write(
                "Nothing to repair — every activity already names its note."
            )

    def repair(self, model, columns, *, dry_run: bool) -> int:
        name = model.__name__
        total = model.objects.count()
        # A row that carries a Note and has nowhere recorded which one. Rows
        # that genuinely have no object — there are a few, and they belong to
        # no feed — are left alone.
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
                obj = (
                    row.payload.get("object") if isinstance(row.payload, dict) else None
                )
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
