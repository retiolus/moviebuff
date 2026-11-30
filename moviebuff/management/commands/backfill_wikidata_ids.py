"""File what Wikidata knows about the titles this server holds: the nightly run, all at once.

Idempotent and interruptible; a title is marked asked only once Wikidata has answered for it.
"""

from __future__ import annotations

import time

from django.core.management.base import BaseCommand, CommandParser

from moviebuff.wikidata_ids import sweep


class Command(BaseCommand):
    help = "Record the identifiers Wikidata gives the films and series catalogued here"

    def add_arguments(self, parser: CommandParser) -> None:
        parser.add_argument(
            "--limit",
            type=int,
            default=None,
            help="Ask about at most this many titles of each kind.",
        )
        parser.add_argument(
            "--dry-run",
            action="store_true",
            help="Ask Wikidata and report what would be written, and write nothing.",
        )

    def handle(self, *args, **opts):
        report = sweep(limit=opts["limit"], dry_run=opts["dry_run"], wait=self._wait)
        self.stdout.write(f"{'would be: ' if opts['dry_run'] else ''}{report}")

    def _wait(self, seconds: int) -> None:
        self.stderr.write(f"Wikidata asked to wait {seconds}s")
        time.sleep(seconds)
