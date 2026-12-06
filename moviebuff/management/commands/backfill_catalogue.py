"""Read from TMDB the catalogue's titles never read whole, or not yet sorted by kind of sensitive
title, or series without an episode length.

Running it again carries on from what is unread.
"""

from __future__ import annotations

from django.conf import settings
from django.core.management.base import BaseCommand, CommandParser
from django.db.models import Q
from django.utils import timezone

from connectors.tmdb_connector import TMDbConnector, TmdbUnavailable
from movies.models import Movie, Watched, Watchlist
from movies.services import refresh_movie
from tv.models import TvShow, TvWatch, TvWatchlist
from tv.services.catalogue import CATALOGUE_TTL, ensure_show

# So many titles in a row without an answer and TMDB is likely down, not the titles.
FAILING_IN_A_ROW = 20
PROGRESS_EVERY = 500


class Command(BaseCommand):
    help = "Read from TMDB the catalogue's titles that were never read whole"

    def add_arguments(self, parser: CommandParser) -> None:
        parser.add_argument(
            "--limit",
            type=int,
            default=0,
            help="Stop after reading this many titles. Zero reads every one.",
        )

    def handle(self, *args, **opts):
        self.failing = 0
        self.asked = 0
        connector = TMDbConnector(api_key=settings.TMDB_API_KEY, raises_unavailable=True)
        budget = opts["limit"] or None
        kept_movies = _kept(Watched.all_viewings.all(), Watchlist.objects.all(), paths=("movie",))
        kept_shows = _kept(
            TvWatch.all_viewings.all(),
            TvWatchlist.objects.all(),
            paths=("show", "season__show", "episode__season__show"),
        )

        def read_movie(row):
            before = row.last_updated
            return refresh_movie(row, connector=connector, force=True).last_updated != before

        def read_show(row):
            before = row.updated_at
            return ensure_show(row.tmdb_id, connector=connector).updated_at != before

        # Read whole only what members keep, which their years are drawn from; the rest of the
        # catalogue only until it is sorted by kind.
        unsorted = Q(sensitive_categories__isnull=True)
        movies = Movie.objects.filter(tmdb_id__isnull=False).order_by("pk")
        # A series read within the day was read with what it lacks: asking again would never end.
        shows = TvShow.objects.filter(
            tmdb_id__isnull=False, updated_at__lt=timezone.now() - CATALOGUE_TTL
        ).order_by("pk")
        filled = dict.fromkeys(("movies", "series"), 0)
        phases = (
            (
                movies.filter(unsorted | Q(last_updated__isnull=True), pk__in=kept_movies),
                read_movie,
                "movies",
            ),
            (
                shows.filter(unsorted | Q(episode_runtime__isnull=True), pk__in=kept_shows),
                read_show,
                "series",
            ),
            (movies.filter(unsorted).exclude(pk__in=kept_movies), read_movie, "movies"),
            (shows.filter(unsorted).exclude(pk__in=kept_shows), read_show, "series"),
        )
        self.total = sum(rows.count() for rows, _read, _counted in phases)
        for rows, read, counted in phases:
            if budget is not None and budget <= 0 or self.failing >= FAILING_IN_A_ROW:
                break
            answered = self._fill(rows, read, budget, counted)
            filled[counted] += answered
            if budget is not None:
                budget -= answered
        self.stdout.write(f"{filled['movies']} movies")
        self.stdout.write(f"{filled['series']} series")
        if self.failing >= FAILING_IN_A_ROW:
            self.stderr.write(
                f"{FAILING_IN_A_ROW} titles in a row got no answer from TMDB; run it again later."
            )

    def _fill(self, rows, read, budget, counted):
        """Read each row from TMDB, up to ``budget`` answers; how many answered.

        A title TMDB no longer has is sorted as none of the kinds, so no run asks for it again.
        """
        kind = "movie" if counted == "movies" else "series"
        filled = 0
        for row in rows.iterator():
            if budget is not None and filled >= budget or self.failing >= FAILING_IN_A_ROW:
                break
            self.asked += 1
            if self.asked % PROGRESS_EVERY == 0:
                self.stdout.write(f"{self.asked}/{self.total} titles")
            try:
                answered = read(row)
            except TmdbUnavailable as error:
                self.failing += 1
                self.stderr.write(f"{kind} {row.tmdb_id}: no answer from TMDB ({error})")
                continue
            self.failing = 0
            if answered:
                filled += 1
                continue
            type(row).objects.filter(pk=row.pk, sensitive_categories__isnull=True).update(
                sensitive_categories=[]
            )
            self.stdout.write(f"{kind} {row.tmdb_id}: TMDB no longer has it")
        return filled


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
