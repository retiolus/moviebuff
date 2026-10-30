"""File the viewings already received against the movies they are about.

Peers' viewings only become reviews as they are ingested, so everything that
arrived before there was somewhere to put it sits in ``FediRemoteActivity`` and
shows on no movie page. This walks what is already stored and files it.
"""

from django.core.management.base import BaseCommand, CommandParser

from fedi.audience import carrying_addressing
from fedi.models import FediRemoteActivity
from fedi.services.movies import upsert_remote_review
from fedi.utils import written_by


class Command(BaseCommand):
    help = "Rebuild movie reviews from the remote activities already stored"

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
                "Dereference a movie this server cannot resolve from the "
                "identifiers the note carries. Costs one request per movie."
            ),
        )

    def handle(self, *args, **opts):
        activities = FediRemoteActivity.objects.filter(
            type__in=["Create", "Update"], payload__object__type="Note"
        ).select_related("remote_actor")
        if opts["host"]:
            activities = activities.filter(remote_actor__host=opts["host"])

        filed = seen = refused = 0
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
            if upsert_remote_review(entry.remote_actor, obj, allow_fetch=opts["fetch"]):
                filed += 1

        self.stdout.write(
            f"{seen} notes read, {filed} filed against a movie, "
            f"{refused} not their sender's, left alone"
        )
