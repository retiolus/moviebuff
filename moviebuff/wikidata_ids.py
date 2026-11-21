"""File what Wikidata knows about the titles this server holds, a batch at a time.

A title is looked up by the TMDB number it already carries, and the item that
carries the same number gives every other identifier it holds: the QID itself,
the catalogues this server can write an address for, and every other one under
the number of the property stating it. Kept, all of them, so that any one names
the title here whatever becomes of the service that issued it.

Wikidata is open to anybody's edits, so an item is read only once it has stood
unedited for a day: a vandal's edit is usually reverted well within that, and an
item touched more recently is asked about again the moment it has stood that
long. Its word ranks below TMDB's and the correspondence tables'
(:data:`moviebuff.catalogues.SOURCE_ORDER`): it fills what they leave empty and
overturns neither.

Nothing ambiguous is guessed at. A TMDB number two items carry names neither of
them, nor does an item carrying the numbers of two titles; a property holding
two values is one this server cannot choose between, so a catalogue it would
publish an address for takes none of them.

All of it runs out of band, on the worker or from the command line — never while
a page is being drawn.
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

# How long an item has to have stood unedited before what it says is kept.
SETTLED_AFTER = timedelta(hours=24)
# How long before a title is asked about again once it has been answered for.
RECHECK_AFTER = timedelta(days=30)
# A busy query service is waited out this many times in a row before a run
# that waits gives up; a run that does not wait stops at the first.
MAX_WAITS = 5
# A batch the service fails on is asked about again a day later rather than at
# the head of every run, where it would stand in front of all the others; and a
# run that fails this many batches in a row is facing an outage, and stops.
FAILED_BACKOFF = timedelta(days=1)
MAX_FAILURES = 3
# The longest value the identifier tables hold.
MAX_VALUE = 255

MODELS = {MOVIE: Movie, TV: TvShow}


@dataclass
class Report:
    """What a run did, in the terms somebody deciding whether to rerun it needs."""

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
    """Name this server the way Wikimedia asks every client to be named.

    Software and version, then how to reach whoever runs it — the operator's own
    contact if they gave one, the server's address otherwise — then the library.
    """
    contact = settings.WIKIDATA_CONTACT or settings.ACTIVITYPUB_DOMAIN
    return f"MovieBuff/{running_version()} ({contact}) python-requests/{requests.__version__}"


def due(model, now=None):
    """The titles of ``model`` that are to be asked about, oldest row first."""
    now = now or timezone.now()
    return model.objects.filter(tmdb_id__isnull=False).filter(
        Q(wikidata_due_at__isnull=True) | Q(wikidata_due_at__lte=now)
    )


def is_due(row, now=None) -> bool:
    """Whether ``row`` is to be asked about, read off the row in hand."""
    return row.tmdb_id is not None and (
        row.wikidata_due_at is None or row.wikidata_due_at <= (now or timezone.now())
    )


def sweep(*, limit=None, dry_run=False, connector=None, wait=None) -> Report:
    """Ask about up to ``limit`` due titles of each kind, a batch to a query.

    ``wait`` is called with the seconds a busy query service asked for, and the
    same batch is asked again; without it the run stops there, keeping what it
    had filed, and whatever was left is still due for the next one. A batch the
    service fails on otherwise is put off for a day and the run goes on, until
    several fail in a row. Nothing is marked as answered that was not.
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
    """Look one batch up, waiting out a busy service if allowed. Says how it went."""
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

    A catalogue this server has a name for is taken only on a single value, and
    only one that its own address reads back unchanged, which is what keeps a
    slug for a season or a malformed number off the wire. Every other property
    is kept under its own number, each value of it, since none of them is ever
    published and any of them names the title here.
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

    One item carrying the TMDB numbers of two titles held here, asked about in
    different batches. Whichever came first would keep the item, and the other
    would be given its identifiers on top of it — so neither is believed.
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

    A vandal's value that stood its day, a slug since corrected, an item merged
    away: Wikidata's word is only ever its latest one. What another source said
    is left alone, as is the IMDb number filled on a film's own row.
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
    """Give a film the IMDb number it lacks, never one in place of TMDB's.

    IMDb is an anchor on the film's own row, which has no word on who set it:
    so Wikidata only fills it while it is empty, and not with a number another
    film already holds.
    """
    if movie.imdb_id or Movie.objects.filter(imdb_id=value).exclude(pk=movie.pk).exists():
        return
    Movie.objects.filter(Q(imdb_id="") | Q(imdb_id__isnull=True), pk=movie.pk).update(imdb_id=value)


def _schedule(kind, row, due_at):
    # ``update`` rather than ``save``: the row is not otherwise touched, and a save
    # would restamp what other columns say about when it was last read.
    MODELS[kind].objects.filter(pk=row.pk).update(wikidata_due_at=due_at)
