import json

from django.core.management.base import BaseCommand, CommandParser

from fedi.services.refresher import refresh_remote_batch


class Command(BaseCommand):
    help = "Run scheduled refresh of remote ActivityPub entities."

    def add_arguments(self, parser: CommandParser) -> None:
        parser.add_argument("--limit", type=int, default=100, help="Max entities to process")
        parser.add_argument(
            "--hard-ttl-days",
            type=int,
            default=30,
            help="Refresh entities not checked for this many days",
        )

    def handle(self, *args, **opts):
        res = refresh_remote_batch(limit=opts["limit"], hard_ttl_days=opts["hard_ttl_days"])
        self.stdout.write(json.dumps(res))
