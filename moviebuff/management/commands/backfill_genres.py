"""Fill in the genres of what was catalogued before they were kept, one TMDB request per title.

Only empty ones are read, so it resumes where it stopped; an unanswered title stays empty.
"""

from __future__ import annotations

import requests
from django.conf import settings
from django.core.management.base import BaseCommand, CommandParser

from connectors.tmdb_connector import TMDbConnector
from moviebuff.facts import tmdb_names
from movies.models import Movie
from tv.models import TvShow


class Command(BaseCommand):
    help = "Fill in the genres TMDB knows for titles catalogued without them"

    def add_arguments(self, parser: CommandParser) -> None:
        parser.add_argument(
            "--limit",
            type=int,
            default=0,
            help="Stop after this many titles. Zero reads every one of them.",
        )

    def handle(self, *args, **opts):
        connector = TMDbConnector(api_key=settings.TMDB_API_KEY)
        budget = opts["limit"] or None

        filled = self._fill(
            Movie.objects.filter(genres=[]).exclude(tmdb_id=None).order_by("pk"),
            lambda row: connector.get_movie_details(row.tmdb_id),
            budget,
        )
        self.stdout.write(f"{filled} films")

        if budget is not None:
            budget -= filled
        if budget is None or budget > 0:
            filled = self._fill(
                TvShow.objects.filter(genres=[]).exclude(tmdb_id=None).order_by("pk"),
                lambda row: connector.get_tv_details(row.tmdb_id),
                budget,
            )
            self.stdout.write(f"{filled} series")

    def _fill(self, rows, read, budget):
        filled = 0
        # Chunked: the catalogue is as long as everything anybody here ever opened.
        for row in rows.iterator():
            if budget is not None and filled >= budget:
                break
            try:
                data = read(row)
            except (requests.RequestException, ValueError) as error:
                self.stderr.write(f"{row.pk}: {error}")
                continue
            genres = tmdb_names(data.get("genres"))
            if not genres:
                continue
            type(row).objects.filter(pk=row.pk).update(genres=genres)
            filled += 1
        return filled
