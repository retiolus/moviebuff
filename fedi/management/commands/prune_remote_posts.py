"""Delete the peers' posts nothing on this server holds on to any more."""

import json
from collections import Counter

from django.core.management.base import BaseCommand, CommandParser

from fedi.services.prune import PRUNE_AFTER_DAYS, orphans, prune


class Command(BaseCommand):
    help = (
        "Delete other servers' posts whose author nobody here follows and that no "
        "member liked, shared or answered, nor any kept post answers — once they "
        "are older than --days. See fedi.services.prune."
    )

    def add_arguments(self, parser: CommandParser) -> None:
        parser.add_argument(
            "--days",
            type=int,
            default=PRUNE_AFTER_DAYS,
            help=f"Keep anything that came in more recently than this (default {PRUNE_AFTER_DAYS})",
        )
        parser.add_argument(
            "--dry-run",
            action="store_true",
            help="Say what would go, by author, and delete nothing",
        )

    def handle(self, *args, **opts):
        found = orphans(days=opts["days"])
        if opts["dry_run"]:
            authors = Counter(author for note in found.values() for author in note.authors)
            self.stdout.write(
                json.dumps(
                    {
                        "dry_run": True,
                        "posts": len(found),
                        "authors": len(authors),
                        "by_author": dict(authors.most_common(20)),
                    }
                )
            )
            return
        self.stdout.write(json.dumps(prune(found)))
