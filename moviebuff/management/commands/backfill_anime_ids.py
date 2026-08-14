"""File the anime catalogue ids against the titles this server already holds.

TMDB says nothing about MyAnimeList, AniDB, AniList or Kitsu, so a title known
here through TMDB alone cannot be recognised by a peer that knows it through one
of those. This reads the mapping that pairs them and records what it says about
the titles this catalogue actually has.

Safe to interrupt and safe to repeat: everything it writes is idempotent, and a
pairing already recorded by a better-placed source is left alone. Run it with
--dry-run first — it is the only routine on this server that can merge two rows,
and the count it reports is what it would do.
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
