"""Ask TMDB which kinds of sensitive title the catalogue's titles are.

Running it again carries on from what is unasked.
"""

from __future__ import annotations

import requests
from django.conf import settings
from django.core.management.base import BaseCommand, CommandParser

from connectors.tmdb_connector import TMDbConnector
from moviebuff.sensitive import categories_in
from movies.models import Movie, Watched, Watchlist
from tv.models import TvShow, TvWatch, TvWatchlist


class Command(BaseCommand):
    help = "Ask TMDB which kinds of sensitive title the catalogue's titles are"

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
        unasked = {"sensitive_categories__isnull": True, "tmdb_id__isnull": False}
        kept_movies = _kept(Watched.all_viewings.all(), Watchlist.objects.all(), paths=("movie",))
        kept_shows = _kept(
            TvWatch.all_viewings.all(),
            TvWatchlist.objects.all(),
            paths=("show", "season__show", "episode__season__show"),
        )

        def read_movie(row):
            return connector.get_movie_details(row.tmdb_id, append="keywords")

        def read_show(row):
            return connector.get_tv_details(row.tmdb_id, append="keywords")

        # What members keep is what others see first: asked before the rest of the catalogue.
        movies = Movie.objects.filter(**unasked).order_by("pk")
        shows = TvShow.objects.filter(**unasked).order_by("pk")
        filled = dict.fromkeys(("movies", "series"), 0)
        for rows, read, counted in (
            (movies.filter(pk__in=kept_movies), read_movie, "movies"),
            (shows.filter(pk__in=kept_shows), read_show, "series"),
            (movies.exclude(pk__in=kept_movies), read_movie, "movies"),
            (shows.exclude(pk__in=kept_shows), read_show, "series"),
        ):
            if budget is not None and budget <= 0:
                break
            asked, answered = self._fill(rows, read, budget)
            filled[counted] += answered
            if budget is not None:
                budget -= asked
        self.stdout.write(f"{filled['movies']} movies")
        self.stdout.write(f"{filled['series']} series")

    def _fill(self, rows, read, budget):
        """Store what TMDB says of each row: how many were asked, and how many answered."""
        asked = filled = 0
        for row in rows.iterator():
            if budget is not None and asked >= budget:
                break
            asked += 1
            try:
                kinds = categories_in(read(row))
            except (requests.RequestException, ValueError) as error:
                self.stderr.write(f"{row.pk}: {error}")
                continue
            if kinds is None:
                continue
            type(row).objects.filter(pk=row.pk).update(sensitive_categories=kinds)
            filled += 1
        return asked, filled


def _kept(*entries, paths):
    """The titles some entry reaches by one of ``paths``, NULL left out: it breaks ``NOT IN``."""
    kept = None
    for rows in entries:
        for path in paths:
            if path.split("__")[0] not in {field.name for field in rows.model._meta.fields}:
                continue
            part = rows.exclude(**{f"{path}__isnull": True}).values(path)
            kept = part if kept is None else kept.union(part)
    return kept
