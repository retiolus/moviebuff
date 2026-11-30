"""File the stored entries that name no title against the titles they are about."""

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
            # A row may predate the rule ingestion holds a post to: filing it would take an address.
            if not written_by(entry.remote_actor_id, obj):
                refused += 1
                continue
            try:
                if file_entry(entry.remote_actor, obj, allow_fetch=opts["fetch"]):
                    filed += 1
            except TITLE_UNANSWERED:
                unanswered += 1
                continue
            # An entry with no grade and no words files no review but still belongs on the account's
            # shelf.
            file_under_title(entry, obj)

        self.stdout.write(
            f"{seen} notes read, {filed} filed against a title, "
            f"{refused} not their sender's, left alone, "
            f"{unanswered} waiting on TMDB or a server to answer"
        )
