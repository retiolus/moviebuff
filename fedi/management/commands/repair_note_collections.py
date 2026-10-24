"""Give the notes raised before a collection existed the one they still lack.

Every note this server builds names where its likes, its boosts and its answers
live, and a server that comes across one follows those addresses to find them.
The three were not built together: ``replies`` came last, so every note raised
before it says nothing about the conversation under it — a thread that exists
here reads, on any other server, as one nobody has ever answered.

A note is rewritten only when the entry behind it changes, so nothing else was
ever going to fix them. This is the repair path, and the symptom it clears is
quiet: the collection is served, it is simply never named.

Safe to run at any time, and again afterwards. It writes only a note that is
missing one, it writes only the address that note's collection has always been
served at, and it leaves alone anything published somewhere else.
"""

from urllib.parse import urlparse

from django.core.management.base import BaseCommand
from django.urls import Resolver404, resolve

from fedi.models import FediActivity
from fedi.services.notes import note_collections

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

    What is already named is left as it stands: an address this server once
    published is one a peer may have followed, and the point here is the
    collection nobody was told about, not a second opinion on the other two.
    """
    if not isinstance(note, dict):
        return False
    note_uuid = _note_uuid(note.get("id"))
    if note_uuid is None:
        return False
    added = False
    for name, collection in note_collections(note_uuid).items():
        if name not in note:
            note[name] = collection
            added = True
    return added


def _note_uuid(note_id):
    """Return the uuid a note of ours is served under, or nothing.

    Read off the address through the router rather than by cutting up the
    string: the route is what decides where a note lives. An address this
    server does not serve is not ours to repair — a boost carries somebody
    else's note, and the collections under it are their business.
    """
    if not isinstance(note_id, str) or not note_id:
        return None
    try:
        match = resolve(urlparse(note_id).path)
    except Resolver404:
        return None
    return match.kwargs.get("note_uuid") if match.url_name == "note_object" else None


def _write(rows) -> int:
    """Store a batch of repaired notes, payload and nothing else."""
    FediActivity.objects.bulk_update(rows, ["payload"])
    return len(rows)
