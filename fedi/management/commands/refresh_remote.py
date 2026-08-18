import json

from django.core.management.base import BaseCommand, CommandParser

from fedi.services.refresher import (
    refresh_actor,
    refresh_recent_replies,
    refresh_reply,
)


class Command(BaseCommand):
    help = "Refresh remote ActivityPub entities (actors, replies)."

    def add_arguments(self, parser: CommandParser) -> None:
        g = parser.add_mutually_exclusive_group(required=False)
        g.add_argument("--replies", action="store_true", help="Refresh recent replies batch")
        g.add_argument("--actor", dest="actor", help="Refresh a specific remote actor by IRI")
        g.add_argument("--iri", dest="iri", help="Refresh a specific object/reply by IRI")
        parser.add_argument(
            "--limit", type=int, default=200, help="Max entities to process in batch mode"
        )
        parser.add_argument(
            "--days", type=int, default=30, help="Look back window for replies batch"
        )

    def handle(self, *args, **opts):
        if opts.get("actor"):
            res = refresh_actor(opts["actor"])
            self.stdout.write(json.dumps(res))
            return
        if opts.get("iri"):
            res = refresh_reply(opts["iri"])
            self.stdout.write(json.dumps(res))
            return
        # Default to batch replies when no specific target
        if opts.get("replies") or True:
            res = refresh_recent_replies(limit=opts["limit"], days=opts["days"])
            self.stdout.write(json.dumps(res))
