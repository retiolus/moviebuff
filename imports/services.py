"""Read an export into a proposal and write what the member approved.

The writes complete, never replace: what is already here outranks the file. Nothing is sent.
"""

from __future__ import annotations

import datetime
from collections import defaultdict
from dataclasses import asdict, replace

import requests
from django.conf import settings
from django.db import transaction
from django.db.models import Count
from django.utils.translation import gettext_lazy as _

from connectors.pages import page_on
from connectors.tmdb_connector import TMDbConnector
from imports.matching import Matcher, normalise
from imports.models import ImportItem, ImportJob
from imports.own_lists import write_lists
from imports.sources import Entry, Refused, source
from imports.writing.films import held_movie, write_movie
from imports.writing.series import held_series, write_series
from imports.writing.shared import Unwritten, joined
from moviebuff.catalogues import MOVIE, TV
from moviebuff.viewing_dates import recorded_on
from moviebuff.viewings import Held
from movies.services import catalogue_movie
from movies.utils import tmdb_poster_url
from tv.models import TvEpisode, TvSeason, TvShow
from tv.services.catalogue import ensure_show

# The largest number an integer column holds, and a small one (a season's).
MAX_INTEGER = 2**31 - 1
MAX_SMALL_INTEGER = 2**15 - 1
MAX_GRADE = 5


class UnreadableExport(Exception):
    """The file is not the export it was said to be."""


def start(user, source_key: str, fileobj, *, filename: str = "") -> ImportJob:
    """Read an uploaded export and file the proposal it becomes.

    ``fileobj`` is the upload, or for a source sent in parts, each part's files by key.
    """
    reader = source(source_key)
    if reader is None:
        raise UnreadableExport(_("That is not a source this server can read."))
    try:
        entries = reader.entries(fileobj)
    except Refused as refused:
        raise UnreadableExport(str(refused)) from refused
    if entries is None:
        raise UnreadableExport(
            _("That file is not a %(source)s export.") % {"source": reader.label}
        )
    if not entries:
        raise UnreadableExport(_("That export holds nothing to import."))
    _rewind(fileobj)
    extras = reader.extras(fileobj)
    with transaction.atomic():
        job = ImportJob.objects.create(
            user=user,
            source=source_key,
            filename=filename[:255],
            total=len(entries),
            lists=[asdict(draft) for draft in extras.lists],
            partial=extras.partial,
            left_out=extras.left_out,
        )
        ImportItem.objects.bulk_create(_items(job, entries))
    return job


def _rewind(upload):
    """Bring every file read for the entries back to its start, for the extras."""
    files = (
        [chosen for of_part in upload.values() for chosen in of_part]
        if isinstance(upload, dict)
        else [upload]
    )
    for chosen in files:
        chosen.seek(0)


def _items(job, entries):
    """Turn the entries into rows, keeping the first of any the source repeats."""
    reader = source(job.source)
    hosts = reader.link_hosts if reader is not None else ()
    seen = set()
    for entry in entries:
        entry = _fitted(entry)
        if entry.source_ref in seen:
            continue
        seen.add(entry.source_ref)
        yield ImportItem(
            job=job,
            source_ref=entry.source_ref[:255],
            kind=MOVIE if entry.is_movie else TV,
            title=entry.title[:255],
            year=entry.year,
            ids=entry.ids,
            link=_link(entry.link, hosts),
            recorded_on=entry.recorded_on,
            shelf=entry.shelf,
            rating=entry.rating,
            review=entry.review,
            watched_date=entry.watched_date,
            rewatch=entry.rewatch,
            episodes_watched=entry.episodes_watched,
            episodes_total=entry.episodes_total,
            season_number=entry.season_number,
            episode_numbers=list(entry.episode_numbers),
            viewings=[[ref, _iso(day)] for ref, day in entry.viewings],
            episode_days={str(number): _iso(day) for number, day in entry.episode_days},
            episode_ratings={str(number): rating for number, rating in entry.episode_ratings},
            spoiler=entry.spoiler,
            lone_episode=entry.lone_episode,
            language=entry.language,
            lists=[list(place) for place in entry.lists],
            state=ImportItem.UNMATCHED,
        )


def _fitted(entry: Entry) -> Entry:
    """Return the entry without the numbers its row cannot hold: an uploaded file says anything."""
    return replace(
        entry,
        year=_within(entry.year, MAX_INTEGER),
        season_number=_within(entry.season_number, MAX_SMALL_INTEGER),
        episodes_watched=_within(entry.episodes_watched, MAX_INTEGER) or 0,
        episodes_total=_within(entry.episodes_total, MAX_INTEGER) or 0,
        episode_numbers=tuple(number for number in entry.episode_numbers if _episode(number)),
        episode_days=tuple(pair for pair in entry.episode_days if _episode(pair[0])),
        rating=entry.rating if _grade(entry.rating) else None,
        episode_ratings=tuple(
            pair for pair in entry.episode_ratings if _episode(pair[0]) and _grade(pair[1])
        ),
    )


def _within(number: int | None, highest: int) -> int | None:
    """Return ``number`` if it lies from zero to ``highest``, else ``None``."""
    return number if number is not None and 0 <= number <= highest else None


def _episode(number: int) -> bool:
    return _within(number, MAX_INTEGER) is not None


def _grade(rating: float | None) -> bool:
    return rating is not None and 0 < rating <= MAX_GRADE


def _link(url: str, hosts) -> str:
    """Keep a source's link only when it is a page on the source's own site the row holds whole."""
    page = page_on(url, hosts)
    return page if len(page) <= ImportItem._meta.get_field("link").max_length else ""


def scan(job, *, matcher=None, limit=None) -> int:
    """Look up the titles still unsettled, returning how many are left after.

    Saved item by item so an interrupted job resumes; ``limit`` makes a dying run cost one batch.
    """
    matcher = matcher or Matcher()
    _mark(job, ImportJob.SCANNING)
    pending = _unsettled(job)
    batch = list(pending[:limit] if limit else pending)
    done = job.scanned
    for item in batch:
        _scan_one(item, matcher)
        done += 1
        job.scanned = done
        job.save(update_fields=["scanned", "updated_at"])
    left = _unsettled(job).count()
    if batch and not left:
        _untick_movies_matched_twice(job)
    job.stats = counts(job)
    # Only finished when nothing is left; a batch ending with more to do leaves the job scanning.
    if not left:
        job.state = ImportJob.REVIEW
        job.scanned = job.total
    job.save(update_fields=["state", "stats", "scanned", "updated_at"])
    return left


def _untick_movies_matched_twice(job):
    """Leave unticked the titles that landed on a movie another title landed on: one is wrong."""
    said = str(_("Another title in this import was matched to this same movie."))
    undecided = job.items.filter(state__in=[ImportItem.MATCHED, ImportItem.DOUBTFUL])
    by_movie = defaultdict(list)
    for item in undecided.exclude(movie=None).only("movie", "title", "year", "note", "state"):
        by_movie[item.movie_id].append(item)
    for rows in by_movie.values():
        # One title twice, a copy in each of two libraries, is no mistake.
        if len({(normalise(row.title), row.year) for row in rows}) < 2:
            continue
        for item in rows:
            if said in item.note:
                continue
            item.state = ImportItem.DOUBTFUL
            item.selected = False
            item.note = " ".join(line for line in (said, item.note) if line)[:255]
            item.save(update_fields=["state", "selected", "note", "updated_at"])


def _unsettled(job):
    """The items nothing has been decided about yet, in the page's order."""
    return job.items.filter(state=ImportItem.UNMATCHED, movie=None, show=None, note="")


def _scan_one(item, matcher):
    try:
        match = matcher.match(_entry_of(item))
    except Exception as error:  # noqa: BLE001 - one bad title must not stop a list
        # A title that breaks the lookup is one the member confirms by hand, not a dead job.
        item.state = ImportItem.UNMATCHED
        item.note = _("This title could not be looked up: %(reason)s") % {
            "reason": str(error)[:150]
        }
        item.save(update_fields=["state", "note", "updated_at"])
        return
    item.movie = match.movie
    item.show = match.show
    item.season = match.season
    item.episode_offset = match.episode_offset
    item.note = str(match.note or "")[:255]
    if match.found:
        # The row is what it turned out to be: Letterboxd files a series as a film, and it is a
        # series from here on.
        item.kind = MOVIE if match.movie else TV
    if not match.found:
        item.state = ImportItem.UNMATCHED
        item.selected = False
        # Always a word: an empty note reads as "never looked at" and the batch loop would return
        # to it forever.
        item.note = item.note or str(_("Nothing here answers to this title."))
    else:
        item.state = ImportItem.MATCHED if match.certain else ImportItem.DOUBTFUL
        # Only a sure match arrives ticked: agreeing to a guess is the member's act.
        item.selected = match.certain
        _hold(item)
    item.save(
        update_fields=[
            "movie",
            "show",
            "season",
            "kind",
            "episode_offset",
            "state",
            "selected",
            "note",
            "held",
            "updated_at",
        ]
    )


def _entry_of(item):
    """Return the item as the shape the matcher reads."""
    return Entry(
        source_ref=item.source_ref,
        kind=item.kind,
        title=item.title,
        year=item.year,
        ids=item.ids or {},
        link=item.link,
        recorded_on=item.recorded_on,
        shelf=item.shelf,
        rating=item.rating,
        review=item.review,
        watched_date=item.watched_date,
        rewatch=item.rewatch,
        episodes_watched=item.episodes_watched,
        episodes_total=item.episodes_total,
        season_number=item.season_number,
        episode_numbers=tuple(item.episode_numbers or ()),
        lone_episode=item.lone_episode,
    )


def candidates(item, query: str, *, year=None) -> list[dict]:
    """Return what this catalogue offers for a correcting row, its own kind first.

    Series may be filed as films; ``year`` is dropped if it finds nothing; never raises.
    """
    connector = TMDbConnector(api_key=settings.TMDB_API_KEY)
    kinds = (MOVIE, TV) if item.is_movie else (TV, MOVIE)
    found = []
    for kind in kinds:
        found.extend(_offer(connector, query, year, kind))
    return [
        _candidate(result, result["media_type"] == MOVIE)
        for result in found
        if isinstance(result.get("id"), int) and result["id"] > 0
    ]


def _offer(connector, query, year, kind) -> list:
    """Ask one of TMDB's catalogues, tagging each hit with the kind it came from."""
    search = connector.search_movie if kind == MOVIE else connector.search_tv
    try:
        raw = search(query, year=year) if year else search(query)
        if not raw and year:
            raw = search(query)
    except (requests.RequestException, ValueError):
        return []
    for result in raw or []:
        result["media_type"] = kind
    return raw or []


def _candidate(result, is_movie) -> dict:
    """Normalise one TMDB hit into what the picker draws, films and shows alike."""
    title = result.get("title") if is_movie else result.get("name")
    date = result.get("release_date") if is_movie else result.get("first_air_date")
    return {
        "kind": MOVIE if is_movie else TV,
        "tmdb_id": result.get("id"),
        "title": title or "",
        "year": (date or "")[:4],
        "overview": result.get("overview") or "",
        "poster_url_thumb": tmdb_poster_url(result.get("poster_path"), size="w185"),
    }


def choose(item, tmdb_id: int, kind: str = "") -> bool:
    """Tie a row to the title the member picked, cataloguing it if need be; says whether it
    worked.
    """
    kind = kind if kind in (MOVIE, TV) else item.kind
    if kind == MOVIE:
        movie = catalogue_movie(tmdb_id)
        if movie is None:
            return False
        item.movie, item.show, item.season = movie, None, None
    else:
        show = ensure_show(tmdb_id)
        if show is None:
            return False
        # Set on the series, not the guessed season: a season number from a wrong series would
        # name one of the right one.
        item.movie, item.show, item.season = None, show, None
    item.kind = kind
    # The offset belonged to the guessed season: on a title the member picked it would name the
    # wrong stretch.
    item.episode_offset = 0
    item.state = ImportItem.MATCHED
    item.selected = True
    item.note = ""
    _hold(item)
    item.save(
        update_fields=[
            "movie",
            "show",
            "season",
            "kind",
            "episode_offset",
            "state",
            "selected",
            "note",
            "held",
            "updated_at",
        ]
    )
    return True


def apply(job, *, limit=None) -> int:
    """Write the items the member ticked, filling gaps and replacing nothing.

    Batched and resumable like the scan; returns how many are left. No entry is delivered.
    """
    _mark(job, ImportJob.APPLYING)
    rows = _unwritten(job).select_related("movie", "show", "season")
    for item in list(rows[:limit] if limit else rows):
        _apply_one(job.user, item, job.source)
    left = _unwritten(job).count()
    if not left:
        write_lists(job)
    job.stats = counts(job)
    if not left:
        job.state = ImportJob.DONE
    job.save(update_fields=["state", "stats", "updated_at"])
    return left


def _unwritten(job):
    """The items the member kept that nothing has been done about yet."""
    return job.items.filter(selected=True).exclude(
        state__in=[ImportItem.APPLIED, ImportItem.UNCHANGED, ImportItem.FAILED]
    )


def _apply_one(user, item, source_key):
    try:
        with transaction.atomic(), recorded_on(item.recorded_on):
            wrote = _write(user, item, source_key)
    except Exception as error:  # noqa: BLE001 - one bad row must not stop a list
        item.state = ImportItem.FAILED
        item.outcome = str(error)[:255]
    else:
        written = bool(wrote) and not isinstance(wrote, Unwritten)
        item.state = ImportItem.APPLIED if written else ImportItem.UNCHANGED
        if not wrote and item.lists:
            wrote = _("Kept for your lists.")
        item.outcome = str(wrote or _("Already on your account."))[:255]
    item.save(update_fields=["state", "outcome", "updated_at"])


def _write(user, item, source_key):
    """Write one item, returning what it did or ``""`` if it had nothing to add."""
    subject = item.subject
    if subject is None:
        return ""
    if isinstance(subject, TvShow | TvSeason | TvEpisode):
        return write_series(user, item, subject, source_key)
    return write_movie(user, item, subject, source_key)


def held_back(user, item) -> str:
    """Why the entry rules hold a matched row back until the member ticks it, or ``""``."""
    subject = item.subject
    if subject is None:
        return ""
    if isinstance(subject, TvShow | TvSeason | TvEpisode):
        return held_series(user, item, subject)
    return held_movie(user, item, subject)


def _hold(item) -> None:
    """Leave a row the entry rules hold back unticked, saying why."""
    item.held = held_back(item.job.user, item)
    if item.held:
        item.selected = False
        doubt = item.note if item.state == ImportItem.DOUBTFUL else ""
        item.state = ImportItem.DOUBTFUL
        item.note = joined(Held(item.held).label, doubt)[:255]


def _iso(day: datetime.date | None) -> str | None:
    return day.isoformat() if day is not None else None


def _mark(job, state):
    job.state = state
    job.last_error = ""
    job.save(update_fields=["state", "last_error", "updated_at"])


def counts(job) -> dict:
    """Return how many items sit in each state, for the page and the record."""
    found = {state: 0 for state, _label in ImportItem.STATE_CHOICES}
    rows = job.items.values("state").order_by().annotate(total=Count("pk"))
    for row in rows:
        found[row["state"]] = row["total"]
    return found


def progress(job) -> dict:
    """How far the running step has got, in the words the page shows: a bare spinner looks like a
    stall.
    """
    if job.state == ImportJob.APPLYING:
        kept = job.items.filter(selected=True).count()
        return {"done": kept - _unwritten(job).count(), "total": kept}
    return {"done": job.scanned, "total": job.total}
