"""Give the entries published before ``relatedWith`` the pieces they never carried.

A catalogue peer reads the work a post is about out of ``tag`` and the entry
itself out of ``relatedWith`` — where the work stands, what it was given, what
was said about it. The pieces were built later than the notes, so every entry
published before them carries its sentence and nothing filable: a catalogue
renders the words and records no viewing. A note is rewritten only when its entry
changes, so nothing else was ever going to reach them.

Two halves, and the second is the one that matters. Writing the pieces onto the
stored payload fixes what a **new** reader fetches — a fresh follower reading the
outbox, a catalogue resolving one of our addresses. It does nothing for a peer
that already holds its copy, because nobody re-reads a post they have. That takes
an ``Update``, which is what ``--deliver`` sends, and which is the whole point of
the exercise: a run without it repairs the payloads silently and leaves every
peer exactly as wrong as it was.

The ``Update`` carries a fresh ``updated``, and has to. A catalogue keeps the day
of the entry from ``published`` and uses ``updated`` only to decide whether what
has arrived is newer than what it holds — so a republished note wearing its
original ``updated`` is discarded unread, and one wearing a new one is taken
without the member's journal moving a day.

Safe to run again. A note that already carries pieces is skipped, one that names
no catalogue work is left alone, and a note that records nothing filable — an
answer, a post from before this server logged anything — is not an entry and gains
nothing. Nothing is delivered for a note written by an import: that is a record
rather than an announcement, and it was never delivered in the first place.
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
            # An entry naming no catalogue work has no pieces to gain: they regard
            # the work, and there is nothing for them to regard.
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

    A TV entry has said it outright in ``watchState`` since the day it existed. A
    film's says ``movieAction``, and the oldest say nothing at all — those are
    read the way a card reads them, out of the sentence they carry. Anything that
    is not an entry answers with nothing and is left alone.
    """
    said = note.get(WATCH_STATE_FIELD)
    if isinstance(said, str) and said in WIRE_STATES:
        return said
    return ACTION_TO_WIRE.get(note_action(note), "")


def _repair(row, note, *, deliver: bool) -> int:
    """Store the pieces, and say the entry again when the peers are to hear it.

    Returns whether anything was republished, which is not the same question as
    whether anything was repaired: a note written by an import is repaired and
    stays quiet, because it was never announced and a decade of viewings said
    again at once is exactly what that rule exists to prevent.
    """
    fields = ["payload", "updated_at"]
    announce = deliver and not row.backfilled
    if announce:
        now = timezone.now().isoformat()
        # See the module docstring: without this the catalogue compares the
        # arriving entry against the one it holds, finds it no newer, and drops it.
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
