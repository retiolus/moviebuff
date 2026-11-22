"""Apply the anime id mapping to the catalogue this server holds, cataloguing nothing new.

A merge happens only for a row with no TMDB number: a peer may have mislabelled the other.
"""

from __future__ import annotations

from dataclasses import dataclass

from moviebuff.catalogues import MOVIE, SOURCE_MAPPING
from movies.merging import merge_movies
from movies.models import Movie
from movies.selectors import resolve_movie
from movies.services import remember_external_id as remember_movie_id
from tv.models import TvSeason, TvShow
from tv.services.external_ids import remember_external_id as remember_tv_id


@dataclass
class Report:
    titles: int = 0
    ids: int = 0
    merged: int = 0
    unknown: int = 0
    pending: int = 0

    def __str__(self) -> str:
        return (
            f"{self.titles} titles, {self.ids} ids, {self.merged} merged, "
            f"{self.unknown} not held here, {self.pending} awaiting ingestion"
        )


def apply_mappings(mappings, *, dry_run=False) -> Report:
    report = Report()
    for mapping in mappings:
        if mapping.kind == MOVIE:
            _apply_movie(mapping, dry_run, report)
        else:
            _apply_series(mapping, dry_run, report)
    return report


def _apply_movie(mapping, dry_run, report):
    anchor = Movie.objects.filter(tmdb_id=mapping.tmdb_id).first()
    if anchor is None:
        report.unknown += 1
        return
    report.titles += 1
    for provider, value in mapping.ids.items():
        anchor = _fold_in_the_row_holding(provider, value, anchor, dry_run, report)
        if not dry_run:
            remember_movie_id(anchor, provider, value, source=SOURCE_MAPPING)
        report.ids += 1


def _fold_in_the_row_holding(provider, value, anchor, dry_run, report):
    """Merge the film already holding this id into the anchor if it is that; return the survivor.

    A row holding the id with its own TMDB number is a different film, left alone.
    """
    held = resolve_movie(provider, value)
    if held is None or held.pk == anchor.pk or held.tmdb_id is not None:
        return anchor
    report.merged += 1
    if dry_run:
        return anchor
    # The older row survives, as everywhere: peers likelier address it. It takes the anchor's TMDB
    # number.
    keep, drop = sorted((anchor, held), key=lambda row: row.pk)
    return merge_movies(keep=keep, drop=drop)


def _apply_series(mapping, dry_run, report):
    show = TvShow.objects.filter(tmdb_id=mapping.tmdb_id).first()
    if show is None:
        report.unknown += 1
        return
    subject = show
    if mapping.season_number is not None:
        subject = TvSeason.objects.filter(show=show, season_number=mapping.season_number).first()
        if subject is None:
            # Seasons are read from TMDB only when opened; counted, not forced: ingesting one would
            # read the whole series.
            report.pending += 1
            return
    report.titles += 1
    for provider, value in mapping.ids.items():
        if not dry_run:
            remember_tv_id(subject, provider, value, source=SOURCE_MAPPING)
        report.ids += 1
