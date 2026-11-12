"""File what Wikidata knows about the titles this server already holds.

What the nightly run does a thousand titles at a time, all at once: every film
and series with a TMDB number that is due — never asked about, answered for a
month ago, or edited on Wikidata too recently to be kept last time — is looked
up a batch to a query, and every identifier its item carries is recorded.

Safe to interrupt and safe to repeat: what is filed is idempotent, a pairing a
better-placed source made is left alone, and a title is marked as asked about
only once Wikidata has answered for it. A busy query service is waited out for
as long as it asks, a few times over, before the run gives up.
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
