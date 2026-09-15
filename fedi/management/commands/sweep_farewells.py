"""Say what a lost delivery task never said, without waiting for the timer."""

import json

from django.core.management.base import BaseCommand, CommandParser
from django.utils import timezone

from fedi.services.farewell import pick_up_the_stranded, stranded
from fedi.tasks import FAREWELL_WINDOW


class Command(BaseCommand):
    help = (
        "Re-queue the actor deletions whose delivery task never ran, and clear "
        "the ones too old to be accepted by anyone now."
    )

    def add_arguments(self, parser: CommandParser) -> None:
        parser.add_argument(
            "--dry-run",
            action="store_true",
            help="Say what would be picked up and change nothing",
        )

    def handle(self, *args, **opts):
        if not opts["dry_run"]:
            self.stdout.write(json.dumps(pick_up_the_stranded()))
            return

        now = timezone.now()
        waiting = [
            {
                "farewell": farewell.id,
                "inbox": farewell.inbox,
                "tries": farewell.attempts,
                "verdict": (
                    "give up" if now - farewell.created_at >= FAREWELL_WINDOW else "pick up"
                ),
            }
            for farewell in stranded(now)
        ]
        self.stdout.write(json.dumps({"dry_run": True, "count": len(waiting), "stranded": waiting}))
