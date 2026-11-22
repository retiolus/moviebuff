"""File the anime catalogue ids (MyAnimeList, AniDB, AniList, Kitsu) against titles already held.

Idempotent and interruptible. Run --dry-run first: it is the only routine that can merge rows.
"""

from __future__ import annotations

from django.core.management.base import BaseCommand, CommandParser

from connectors.anime_lists_connector import AnimeListsConnector, mappings_in
from moviebuff.anime_backfill import apply_mappings


class Command(BaseCommand):
    help = "Record the MyAnimeList, AniDB, AniList and Kitsu ids of what is catalogued"

    def add_arguments(self, parser: CommandParser) -> None:
        parser.add_argument(
            "--from",
            dest="path",
            default="",
            help="Read a copy already on disk instead of fetching the published one.",
        )
        parser.add_argument(
            "--dry-run",
            action="store_true",
            help="Report what would be written and written off, and write nothing.",
        )

    def handle(self, *args, **opts):
        connector = AnimeListsConnector()
        path = opts["path"]
        entries = connector.read(path) if path else connector.fetch()
        if entries is None:
            self.stderr.write("the mapping could not be read")
            return
        mappings = mappings_in(entries)
        self.stdout.write(f"{len(entries)} entries, {len(mappings)} usable")
        report = apply_mappings(mappings, dry_run=opts["dry_run"])
        self.stdout.write(f"{'would be: ' if opts['dry_run'] else ''}{report}")
