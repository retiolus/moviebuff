"""File the entries already received against the titles they are about.

Peers' viewings only become reviews as they are ingested, so everything that
arrived before there was somewhere to put it sits in ``FediRemoteActivity`` and
shows on no title's page and no shelf. This walks what is already stored and files it.
"""

from django.core.management.base import BaseCommand, CommandParser

from fedi.audience import carrying_addressing
from fedi.models import FediRemoteActivity
from fedi.services.movies import TITLE_UNANSWERED
from fedi.services.remote_sync import file_entry, file_under_title
from fedi.utils import written_by


class Command(BaseCommand):
    help = "Rebuild film and TV reviews from the remote activities already stored"

    def add_arguments(self, parser: CommandParser) -> None:
        parser.add_argument(
            "--host",
            default="",
            help="Only activities from this peer",
        )
        parser.add_argument(
            "--fetch",
            action="store_true",
            help=(
                "Dereference a title this server cannot resolve from the "
                "identifiers the note carries. Costs one request per title."
            ),
        )

    def handle(self, *args, **opts):
        activities = FediRemoteActivity.objects.filter(
            type__in=["Create", "Update"], payload__object__type="Note"
        ).select_related("remote_actor")
        if opts["host"]:
            activities = activities.filter(remote_actor__host=opts["host"])

        filed = seen = refused = unanswered = 0
        # Oldest first, so an edit stored after the note it replaces wins.
        for entry in activities.order_by("created_at", "pk").iterator():
            obj = carrying_addressing(entry.payload, entry.payload.get("object"))
            if not isinstance(obj, dict):
                continue
            seen += 1
            # A row may predate the rule ingestion now holds a post to. Filing it
            # would pair what it claims for good, and take an address from its author.
            if not written_by(entry.remote_actor_id, obj):
                refused += 1
                continue
            try:
                if file_entry(entry.remote_actor, obj, allow_fetch=opts["fetch"]):
                    filed += 1
            except TITLE_UNANSWERED:
                unanswered += 1
                continue
            # Whatever the entry came to: one with no grade and no words files no
            # review and still belongs on the account's shelf, under the film just
            # brought in.
            file_under_title(entry, obj)

        self.stdout.write(
            f"{seen} notes read, {filed} filed against a title, "
            f"{refused} not their sender's, left alone, "
            f"{unanswered} waiting on TMDB or a server to answer"
        )
