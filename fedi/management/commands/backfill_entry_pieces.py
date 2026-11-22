"""Give the entries published before ``relatedWith`` the pieces they never carried.

Peers holding a copy need ``--deliver``: an ``Update`` with a fresh ``updated``, else it is dropped.
"""

from uuid import uuid4

from django.core.management.base import BaseCommand
from django.db import transaction
from django.urls import reverse
from django.utils import timezone

from fedi.cards import note_action
from fedi.models import FediActivity
from fedi.services.movies import ACTION_TO_WIRE
from fedi.services.pieces import WIRE_STATES, attach_pieces
from fedi.services.tv import WATCH_STATE_FIELD
from fedi.utils import absolute_url, enqueue_fanout

BATCH = 500


class Command(BaseCommand):
    help = "Attach the relatedWith pieces to entries published before they existed"

    def add_arguments(self, parser):
        parser.add_argument(
            "--dry-run",
            action="store_true",
            help="Say what would be repaired without writing anything",
        )
        parser.add_argument(
            "--deliver",
            action="store_true",
            help="Republish each repaired entry as an Update, so peers holding a copy re-read it",
        )
        parser.add_argument(
            "--limit",
            type=int,
            default=0,
            help="Stop after this many entries, so a long backlog can be sent in batches",
        )

    def handle(self, *args, **opts):
        rows = (
            FediActivity.objects.filter(payload__object__type="Note", deleted_at__isnull=True)
            .exclude(type="Delete")
            .select_related("actor")
        )
        total = rows.count()
        limit = opts["limit"]
        repairable = written = announced = 0

        for row in rows.iterator(chunk_size=BATCH):
            note = row.payload.get("object")
            if not isinstance(note, dict) or "relatedWith" in note:
                continue
            status = _wire_status(note)
            if not status:
                continue
            attach_pieces(note, status)
            # An entry naming no catalogue work has no pieces to gain.
            if "relatedWith" not in note:
                continue
            repairable += 1
            if opts["dry_run"]:
                continue
            written += 1
            announced += _repair(row, note, deliver=opts["deliver"])
            if limit and written >= limit:
                break

        self.stdout.write(f"{total} notes, {repairable} entries carrying no pieces")
        if opts["dry_run"]:
            self.stdout.write(f"{repairable} would be repaired")
            return
        self.stdout.write(f"{written} repaired, {announced} republished as an Update")
        if written and not opts["deliver"]:
            self.stdout.write(
                "Nothing was delivered: a peer already holding these posts still reads "
                "them as plain messages. Run again with --deliver to say them again."
            )


def _wire_status(note) -> str:
    """The shelf word a stored note records, in the vocabulary a piece speaks.

    A TV entry says it in ``watchState``, a film in ``movieAction``; the oldest in the sentence.
    """
    said = note.get(WATCH_STATE_FIELD)
    if isinstance(said, str) and said in WIRE_STATES:
        return said
    return ACTION_TO_WIRE.get(note_action(note), "")


def _repair(row, note, *, deliver: bool) -> int:
    """Store the pieces, and say the entry again when the peers are to hear it.

    Returns whether anything was republished: an import's note is repaired but stays quiet.
    """
    fields = ["payload", "updated_at"]
    announce = deliver and not row.backfilled
    if announce:
        now = timezone.now().isoformat()
        # A fresh ``updated``: without it the catalogue finds the entry no newer than its copy and
        # drops it.
        note["updated"] = now
        row.payload["updated"] = now
        row.ap_id = row.payload["id"] = absolute_url(reverse("activity", args=[uuid4()]))
        row.type = row.payload["type"] = "Update"
        fields += ["ap_id", "type"]
    with transaction.atomic():
        row.save(update_fields=fields)
        if announce:
            transaction.on_commit(lambda: enqueue_fanout(row))
    return int(announce)
