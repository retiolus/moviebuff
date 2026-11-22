"""Store the identifiers Wikidata holds for the titles this server has, a batch at a time.

An item is read once unedited for a day (vandalism); ambiguity is never guessed.
"""

from __future__ import annotations

import logging
from collections import Counter
from dataclasses import dataclass
from datetime import timedelta

import requests
from django.conf import settings
from django.db import transaction
from django.db.models import Q
from django.utils import timezone

from connectors.wikidata_connector import (
    BATCH,
    PROVIDERS,
    WikidataBusy,
    WikidataConnector,
    WikidataError,
)
from moviebuff.catalogues import (
    MOVIE,
    SOURCE_PEER,
    SOURCE_WIKIDATA,
    TV,
    catalogue_url,
    ids_in,
)
from moviebuff.version import running_version
from movies.models import PROVIDER_IMDB, PROVIDER_WIKIDATA, Movie, MovieExternalId
from movies.services import remember_external_id as remember_movie_id
from tv.models import TvExternalId, TvShow
from tv.services.external_ids import remember_external_id as remember_tv_id

logger = logging.getLogger(__name__)

# How long an item must stand unedited before it is believed.
SETTLED_AFTER = timedelta(hours=24)
# How long before an answered title is asked about again.
RECHECK_AFTER = timedelta(days=30)
# Busy-service waits before a waiting run gives up; a run that does not wait stops at the first.
MAX_WAITS = 5
# A failed batch is put off a day so it does not block every run; several in a row is an outage and
# stops it.
FAILED_BACKOFF = timedelta(days=1)
MAX_FAILURES = 3
MAX_VALUE = 255

MODELS = {MOVIE: Movie, TV: TvShow}


@dataclass
class Report:
    titles: int = 0
    ids: int = 0
    missing: int = 0
    ambiguous: int = 0
    deferred: int = 0
    failed: int = 0
    stopped: str = ""

    def __str__(self) -> str:
        line = (
            f"{self.titles} titles, {self.ids} ids, {self.missing} not on Wikidata, "
            f"{self.ambiguous} ambiguous, {self.deferred} edited too recently, "
            f"{self.failed} put off after a failure"
        )
        return f"{line}; stopped: {self.stopped}" if self.stopped else line


def user_agent() -> str:
    """Name this server the way Wikimedia asks every client to be named."""
    contact = settings.WIKIDATA_CONTACT or settings.ACTIVITYPUB_DOMAIN
    return f"MovieBuff/{running_version()} ({contact}) python-requests/{requests.__version__}"


def due(model, now=None):
    now = now or timezone.now()
    return model.objects.filter(tmdb_id__isnull=False).filter(
        Q(wikidata_due_at__isnull=True) | Q(wikidata_due_at__lte=now)
    )


def is_due(row, now=None) -> bool:
    return row.tmdb_id is not None and (
        row.wikidata_due_at is None or row.wikidata_due_at <= (now or timezone.now())
    )


def sweep(*, limit=None, dry_run=False, connector=None, wait=None) -> Report:
    """Ask about up to ``limit`` due titles of each kind, a batch to a query.

    Without ``wait`` a busy service stops the run, keeping what was filed.
    """
    connector = connector or WikidataConnector(user_agent())
    report = Report()
    failures = 0
    for kind, model in MODELS.items():
        after, taken = 0, 0
        while limit is None or taken < limit:
            size = BATCH if limit is None else min(BATCH, limit - taken)
            rows = list(due(model).filter(pk__gt=after).order_by("pk")[:size])
            if not rows:
                break
            outcome = _ask(kind, rows, connector, dry_run, report, wait)
            if outcome is _STOP:
                return report
            failures = failures + 1 if outcome is _FAILED else 0
            if failures >= MAX_FAILURES:
                return report
            after, taken = rows[-1].pk, taken + len(rows)
    return report


_ASKED, _FAILED, _STOP = object(), object(), object()


def _ask(kind, rows, connector, dry_run, report, wait):
    waits = 0
    while True:
        try:
            look_up(kind, rows, connector=connector, dry_run=dry_run, report=report)
            return _ASKED
        except WikidataBusy as busy:
            if wait is None or waits >= MAX_WAITS:
                report.stopped = str(busy)
                logger.warning("wikidata.sweep.busy retry_after=%s", busy.retry_after)
                return _STOP
            waits += 1
            wait(busy.retry_after)
        except WikidataError as error:
            report.stopped = str(error)
            report.failed += len(rows)
            logger.warning("wikidata.sweep.failed error=%s titles=%s", error, len(rows))
            if not dry_run:
                put_off = timezone.now() + FAILED_BACKOFF
                MODELS[kind].objects.filter(pk__in=[row.pk for row in rows]).update(
                    wikidata_due_at=put_off
                )
            return _FAILED


def look_up(kind, rows, *, connector, dry_run=False, report=None) -> Report:
    """Ask about one batch of titles of ``kind`` and file what the answer says.

    Raises what the connector raises, before anything is written.
    """
    report = report if report is not None else Report()
    by_number = {row.tmdb_id: row for row in rows if row.tmdb_id is not None}
    found = connector.items_for(kind, by_number)
    now = timezone.now()
    # An item carrying two of the numbers names neither title for certain.
    claimed = Counter(items[0].qid for items in found.values() if len(items) == 1)
    for number, row in by_number.items():
        items = found.get(number, [])
        if not items:
            report.missing += 1
            due_at = now + RECHECK_AFTER
        elif (
            len(items) > 1 or claimed[items[0].qid] > 1 or _held_elsewhere(kind, row, items[0].qid)
        ):
            report.ambiguous += 1
            due_at = now + RECHECK_AFTER
        elif items[0].modified is None or now - items[0].modified < SETTLED_AFTER:
            report.deferred += 1
            due_at = (items[0].modified or now) + SETTLED_AFTER
        else:
            ids = identifiers(kind, items[0])
            report.titles += 1
            report.ids += len(ids)
            if not dry_run:
                with transaction.atomic():
                    _file(kind, row, ids)
                    _schedule(kind, row, now + RECHECK_AFTER)
            continue
        if not dry_run:
            _schedule(kind, row, due_at)
    return report


def identifiers(kind, item) -> list[tuple[str, str]]:
    """The identifiers an item gives a title, as provider and value.

    A named catalogue is taken only on a single value its address reads back unchanged.
    """
    ids = [(PROVIDER_WIKIDATA, item.qid)]
    named = PROVIDERS[kind]
    for prop, values in sorted(item.claims.items()):
        if prop not in named:
            ids.extend((prop, value) for value in values if len(value) <= MAX_VALUE)
            continue
        provider, prefix = named[prop]
        if len(values) != 1 or not values[0].startswith(prefix):
            continue
        value = values[0].removeprefix(prefix)
        url = catalogue_url(kind, provider, value)
        if url and ids_in(kind, [url]).get(provider) == value:
            ids.append((provider, value))
    return ids


def _held_elsewhere(kind, row, qid) -> bool:
    """Whether this server already pairs the item with another title, on its own word.

    An item carrying the TMDB numbers of two held titles is believed for neither.
    """
    model = MovieExternalId if kind == MOVIE else TvExternalId
    subject = {"movie": row} if kind == MOVIE else {"show": row}
    held = model.objects.filter(provider=PROVIDER_WIKIDATA, value=qid).exclude(source=SOURCE_PEER)
    return held.exclude(**subject).exists()


def _file(kind, row, ids):
    _withdraw(row, ids)
    for provider, value in ids:
        if kind == MOVIE and provider == PROVIDER_IMDB:
            _fill_imdb(row, value)
        elif kind == MOVIE:
            remember_movie_id(row, provider, value, source=SOURCE_WIKIDATA)
        else:
            remember_tv_id(row, provider, value, source=SOURCE_WIKIDATA)


def _withdraw(row, ids):
    """Drop what Wikidata said about this title last time and says no more.

    What another source said, and the IMDb number on a film's own row, is left alone.
    """
    said = set(ids)
    stale = [
        pk
        for pk, provider, value in row.external_ids.filter(source=SOURCE_WIKIDATA).values_list(
            "pk", "provider", "value"
        )
        if (provider, value) not in said
    ]
    row.external_ids.filter(pk__in=stale).delete()


def _fill_imdb(movie, value):
    """Give a film the IMDb number it lacks, never one another film holds."""
    if movie.imdb_id or Movie.objects.filter(imdb_id=value).exclude(pk=movie.pk).exists():
        return
    Movie.objects.filter(Q(imdb_id="") | Q(imdb_id__isnull=True), pk=movie.pk).update(imdb_id=value)


def _schedule(kind, row, due_at):
    # ``update``, not ``save``: a save would restamp when other columns were last read.
    MODELS[kind].objects.filter(pk=row.pk).update(wikidata_due_at=due_at)
