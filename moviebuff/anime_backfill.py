"""Apply the anime id mapping to the catalogue this server actually holds.

The mapping covers some 8000 titles; this server holds whatever its members have
opened. Only the overlap is written, and nothing is catalogued from the mapping
alone — importing a catalogue nobody asked for is a different thing from filing
the ids of the one that is here.

The one destructive move it can make is a merge, and it is deliberately hard to
reach. The mapping saying an id and an anchor name one title is not on its own a
reason to fold two rows together: the row holding the id may simply have been
mislabelled by a peer. It is folded only when that row has no anchor of its own
to be wrong about — which is to say when it exists only because somebody's note
mentioned it, and the mapping has now told us what it was all along.
"""

from __future__ import annotations

from dataclasses import dataclass

from moviebuff.catalogues import MOVIE, SOURCE_MAPPING
from movies.models import Movie
from movies.selectors import resolve_movie
from movies.services import merge_movies
from movies.services import remember_external_id as remember_movie_id
from tv.models import TvSeason, TvShow
from tv.services import remember_external_id as remember_tv_id


@dataclass
class Report:
    """What a run did, in the terms somebody deciding whether to rerun it needs."""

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
    """File what the mapping says about the titles this server holds."""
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
    """Merge the film already holding this id into the anchor, when that is what it is.

    Returns the surviving film, which the caller goes on filing against.

    A row holding the id and carrying its own TMDB number is a different film
    that something got wrong; the id is taken over from it further up and the two
    rows are left alone. A row holding it with no number of its own is the one
    case where the mapping is telling us what an otherwise nameless row was: it
    exists because a peer's note mentioned a title nothing here could place, and
    that title has just been placed.
    """
    held = resolve_movie(provider, value)
    if held is None or held.pk == anchor.pk or held.tmdb_id is not None:
        return anchor
    report.merged += 1
    if dry_run:
        return anchor
    # The older row survives, as everywhere else: it is the one peers are likelier
    # to already address. Whichever it is, the survivor takes on the anchor's TMDB
    # number and the other's address is kept.
    keep, drop = sorted((anchor, held), key=lambda row: row.pk)
    return merge_movies(keep=keep, drop=drop)


def _apply_series(mapping, dry_run, report):
    show = TvShow.objects.filter(tmdb_id=mapping.tmdb_id).first()
    if show is None:
        report.unknown += 1
        return
    subject = show
    if mapping.season_number is not None:
        subject = TvSeason.objects.filter(
            show=show, season_number=mapping.season_number
        ).first()
        if subject is None:
            # Seasons are read from TMDB only when somebody opens one, so a season
            # nobody has opened has no row to file anything against yet. Counted
            # rather than forced: ingesting it here would read the whole series
            # from TMDB to record an id.
            report.pending += 1
            return
    report.titles += 1
    for provider, value in mapping.ids.items():
        if not dry_run:
            remember_tv_id(subject, provider, value, source=SOURCE_MAPPING)
        report.ids += 1
