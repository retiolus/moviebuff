"""Ask TMDB whether the titles members have rated are sexual content.

Only rated titles reach the guest's front page; running it again carries on from what is unasked.
"""

from __future__ import annotations

import requests
from django.conf import settings
from django.core.management.base import BaseCommand, CommandParser

from connectors.tmdb_connector import TMDbConnector
from moviebuff.facts import tmdb_adult
from movies.models import Movie, Watched
from tv.models import TvShow, TvWatch


class Command(BaseCommand):
    help = "Ask TMDB whether the titles members have rated are sexual content"

    def add_arguments(self, parser: CommandParser) -> None:
        parser.add_argument(
            "--limit",
            type=int,
            default=0,
            help="Stop after asking about this many titles. Zero asks about every one.",
        )

    def handle(self, *args, **opts):
        connector = TMDbConnector(api_key=settings.TMDB_API_KEY)
        budget = opts["limit"] or None
        rated_movies = Watched.all_viewings.filter(rating__isnull=False).values("movie")
        rated_shows = TvWatch.all_viewings.filter(rating__isnull=False)
        movies = Movie.objects.filter(adult=None, pk__in=rated_movies).exclude(tmdb_id=None)
        shows = (
            TvShow.objects.filter(adult=None)
            .filter(
                pk__in=rated_shows.values("show")
                .union(rated_shows.values("season__show"))
                .union(rated_shows.values("episode__season__show"))
            )
            .exclude(tmdb_id=None)
        )

        asked, filled = self._fill(
            movies.order_by("pk"),
            lambda row: connector.get_movie_details(row.tmdb_id, append="keywords"),
            budget,
        )
        self.stdout.write(f"{filled} movies")
        if budget is not None:
            budget -= asked
        if budget is None or budget > 0:
            _asked, filled = self._fill(
                shows.order_by("pk"),
                lambda row: connector.get_tv_details(row.tmdb_id, append="keywords"),
                budget,
            )
            self.stdout.write(f"{filled} series")

    def _fill(self, rows, read, budget):
        """Store what TMDB says of each row: how many were asked, and how many answered."""
        asked = filled = 0
        for row in rows.iterator():
            if budget is not None and asked >= budget:
                break
            asked += 1
            try:
                adult = tmdb_adult(read(row))
            except (requests.RequestException, ValueError) as error:
                self.stderr.write(f"{row.pk}: {error}")
                continue
            if adult is None:
                continue
            type(row).objects.filter(pk=row.pk).update(adult=adult)
            filled += 1
        return asked, filled
