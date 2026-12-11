"""Read an export into a proposal and write what the member approved.

The writes complete, never replace: what is already here outranks the file. Nothing is sent.
"""

from __future__ import annotations

import datetime
import hashlib
from collections import defaultdict
from dataclasses import asdict, replace

import requests
from django.conf import settings
from django.db import transaction
from django.db.models import Count
from django.utils import timezone, translation
from django.utils.translation import gettext_lazy as _
from django.utils.translation import ngettext

from connectors.pages import page_on
from connectors.tmdb_connector import TMDbConnector
from imports.matching import Matcher, normalise
from imports.models import ImportItem, ImportJob
from imports.own_lists import write_lists
from imports.selectors import unfinished_job
from imports.sources import Entry, Refused, source
from imports.writing.films import held_movie, write_movie
from imports.writing.series import held_series, write_series
from imports.writing.shared import Unwritten, joined
from moviebuff.catalogues import MOVIE, TV
from moviebuff.sensitive_titles import (
    NOT_SHOWN,
    categories_of,
    hidden_categories,
    hit_categories,
    shown_to,
    warned_hits,
)
from moviebuff.viewing_dates import recorded_on
from moviebuff.viewings import Held, one_gesture_at_a_time
from movies.services import catalogue_movie, read_whole
from movies.utils import tmdb_poster_url
from tv.models import TvEpisode, TvSeason, TvShow
from tv.services.catalogue import ensure_show
from users.guests import is_guest
from users.models import language_of
from users.selectors_sign_ups import sign_up_settings

# The largest number an integer column holds, and a small one (a season's).
MAX_INTEGER = 2**31 - 1
MAX_SMALL_INTEGER = 2**15 - 1
MAX_GRADE = 5


class UnreadableExport(Exception):
    """The file is not the export it was said to be."""


def start(user, source_key: str, fileobj, *, filename: str = "") -> ImportJob:
    """Read an uploaded export and file the proposal it becomes.

    ``fileobj`` is the upload, or for a source sent in parts, each part's files by key. A guest's
    keeps only the latest titles, and is written without a review.
    """
    reader = source(source_key)
    if reader is None:
        raise UnreadableExport(_("MovieBuff cannot import from that source."))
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
    guest = is_guest(user)
    most = sign_up_settings().guest_titles if guest else None
    shortfall = ""
    if most is not None and len(entries) > most:
        entries = sorted(entries, key=_last_seen, reverse=True)[:most]
        with translation.override(language_of(user)):
            shortfall = ngettext(
                "Only the latest title was read.",
                "Only the latest %(count)s titles were read.",
                most,
            ) % {"count": most}
    _rewind(fileobj)
    extras = reader.extras(fileobj)
    with transaction.atomic():
        # Checked under the member's lock: two imports filed at once both pass a check made before.
        one_gesture_at_a_time(user)
        if unfinished_job(user) is not None:
            raise UnreadableExport(
                _("Finish or discard the import you already have before starting another.")
            )
        # One history per guest, whichever way it came: it is written without a review.
        if guest and user.import_jobs.exists():
            raise UnreadableExport(_("Your history is already here."))
        job = ImportJob.objects.create(
            user=user,
            source=source_key,
            filename=filename[:255],
            total=len(entries),
            lists=[asdict(draft) for draft in extras.lists],
            partial=extras.partial,
            left_out=extras.left_out,
            unreviewed=guest,
            shortfall=shortfall,
        )
        ImportItem.objects.bulk_create(_items(job, entries))
    return job


def _last_seen(entry: Entry) -> datetime.date:
    """The latest day an entry was seen, else recorded, the oldest possible when it names none."""
    seen = [
        entry.watched_date,
        *(day for _ref, day in entry.viewings),
        *(day for _number, day in entry.episode_days),
    ]
    days = [day for day in seen if day is not None] or [entry.recorded_on]
    return max((day for day in days if day is not None), default=datetime.date.min)


def _rewind(upload):
    """Bring every file read for the entries back to its start, for the extras."""
    files = (
        [chosen for of_part in upload.values() for chosen in of_part]
        if isinstance(upload, dict)
        else [upload]
    )
    for chosen in files:
        chosen.seek(0)


REF_LENGTH = ImportItem._meta.get_field("source_ref").max_length


def _held_ref(ref: str) -> str:
    """The reference as a row holds it: one too long ends in a digest, so two stay two."""
    if len(ref) <= REF_LENGTH:
        return ref
    digest = hashlib.sha256(ref.encode()).hexdigest()[:16]
    return f"{ref[: REF_LENGTH - len(digest) - 1]}#{digest}"


def _items(job, entries):
    """Turn the entries into rows, keeping the first of any the source repeats."""
    reader = source(job.source)
    hosts = reader.link_hosts if reader is not None else ()
    seen = set()
    for entry in entries:
        entry = _fitted(entry)
        ref = _held_ref(entry.source_ref)
        if ref in seen:
            continue
        seen.add(ref)
        yield ImportItem(
            job=job,
            source_ref=ref,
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
            viewings=[[_held_ref(ref), _iso(day)] for ref, day in entry.viewings],
            episode_days={str(number): _iso(day) for number, day in entry.episode_days},
            episode_ratings={str(number): rating for number, rating in entry.episode_ratings},
            spoiler=entry.spoiler,
            lone_episode=entry.lone_episode,
            whole=entry.whole,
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
    hidden = hidden_categories(job.user)
    matcher = matcher or Matcher(hidden=hidden)
    _mark(job, ImportJob.SCANNING)
    pending = _unsettled(job)
    batch = list(pending[:limit] if limit else pending)
    before = _last_decisions(job, [item.source_ref for item in batch])
    done = job.scanned
    for item in batch:
        _scan_one(item, matcher, before.get(item.source_ref), hidden)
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


@transaction.atomic
def rescan_doubtful(job) -> int:
    """Send a Letterboxd import's doubtful rows back to the lookup, sparing the member's choices.

    Returns how many went back; a row the lookup made a series is a movie again, as in the file.
    """
    if job.source != "letterboxd":
        raise ValueError(f"only a Letterboxd import is looked up again, not {job.source}")
    job = ImportJob.objects.select_for_update().filter(pk=job.pk, state=ImportJob.REVIEW).first()
    if job is None:
        return 0
    count = job.items.filter(
        state=ImportItem.DOUBTFUL, picked=False, selected=False, held=""
    ).update(
        state=ImportItem.UNMATCHED,
        kind=MOVIE,
        movie=None,
        show=None,
        season=None,
        episode_offset=0,
        note="",
        updated_at=timezone.now(),
    )
    if count:
        job.state = ImportJob.SCANNING
        job.scanned = max(job.total - count, 0)
        job.save(update_fields=["state", "scanned", "updated_at"])
    return count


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


def _last_decisions(job, refs) -> dict[str, ImportItem]:
    """Return the member's own decision on each title in their last import of the same source.

    A title is known by the source's own reference; a decision is a pick or a title left out.
    """
    last = (
        ImportItem.objects.filter(job__user=job.user, job__source=job.source, source_ref__in=refs)
        .exclude(job=job)
        # A row still waiting says nothing, unless the member picked it: an import stopped before
        # it, or finished without it, leaves the last decision standing.
        .exclude(state__in=ImportItem.PENDING, picked=False)
        .select_related("movie", "show")
        .order_by("source_ref", "-job__created_at", "-job__pk")
        .distinct("source_ref")
    )
    # A pick the member then unticked is no longer theirs to carry.
    return {
        item.source_ref: item
        for item in last
        if item.state == ImportItem.LEFT_OUT or (item.picked and item.selected)
    }


def _scan_one(item, matcher, before=None, hidden=()):
    left_out = before is not None and before.state == ImportItem.LEFT_OUT
    picked = before.movie or before.show if before is not None and not left_out else None
    if picked is not None and not set(hidden).intersection(categories_of(picked)):
        _picked_again(item, before)
        return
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
    if left_out:
        item.state = ImportItem.DOUBTFUL if match.found else ImportItem.UNMATCHED
        item.selected = False
        item.note = joined(_("You left this one out in your last import."), item.note)[:255]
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
    offered = [
        _candidate(result, result["media_type"] == MOVIE)
        for result in found
        if isinstance(result.get("id"), int) and result["id"] > 0
    ]
    return warned_hits(offered, item.job.user)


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
        "categories": hit_categories(result),
    }


def _picked_again(item, before) -> None:
    """Tie a row to the title the member picked for it last time, ticked as a pick is."""
    _tie(item, before.movie or before.show)
    item.note = str(_("You picked this one in your last import."))
    _hold(item)
    item.save(update_fields=_TIED_FIELDS)


def choose(item, tmdb_id: int, kind: str = "") -> bool | None:
    """Tie a row to the title the member picked, cataloguing it if need be.

    ``False`` if TMDB could not be read, ``None`` if the row was settled meanwhile or the title is
    of a kind hidden from the member.
    """
    kind = kind if kind in (MOVIE, TV) else item.kind
    work = catalogue_movie(tmdb_id) if kind == MOVIE else ensure_show(tmdb_id)
    if work is None:
        return False
    # The picker leaves these out (:func:`candidates`): only a crafted request names one.
    if not shown_to(item.job.user, work):
        return None
    _tie(item, work)
    item.note = ""
    _hold(item)
    # Only while it still waits: another page may have written it, or finished the import, during
    # the TMDB read.
    fields = {name: getattr(item, name) for name in _TIED_FIELDS if name != "updated_at"}
    tied = ImportItem.objects.filter(
        pk=item.pk, state__in=ImportItem.PENDING, job__state=ImportJob.REVIEW
    ).update(**fields, updated_at=timezone.now())
    return True if tied else None


_TIED_FIELDS = [
    "movie",
    "show",
    "season",
    "kind",
    "episode_offset",
    "state",
    "selected",
    "picked",
    "note",
    "held",
    "updated_at",
]


def _tie(item, work) -> None:
    """Match a row to a film or a series the member chose, and tick it."""
    if isinstance(work, TvShow):
        # Set on the series, not the guessed season: a season number from a wrong series would
        # name one of the right one.
        item.movie, item.show, item.season, item.kind = None, work, None, TV
    else:
        item.movie, item.show, item.season, item.kind = work, None, None, MOVIE
    # The offset belonged to the guessed season: on a title the member picked it would name the
    # wrong stretch.
    item.episode_offset = 0
    item.state = ImportItem.MATCHED
    item.selected = True
    item.picked = True


def apply(job, *, limit=None) -> int:
    """Write the items the member ticked, filling gaps and replacing nothing.

    Batched and resumable like the scan; returns how many are left. No entry is delivered.
    The job then waits on the member again, unless nothing is left for them to decide.
    """
    _mark(job, ImportJob.APPLYING)
    rows = unwritten(job).select_related("movie", "show", "season")
    connector = TMDbConnector(api_key=settings.TMDB_API_KEY)
    hidden = set(hidden_categories(job.user))
    for item in list(rows[:limit] if limit else rows):
        if _read_whole(item, connector, hidden):
            _apply_one(job.user, item, job.source)
    left = unwritten(job).count()
    if not left:
        write_lists(job)
        job.state = ImportJob.DONE if settled(job) else ImportJob.REVIEW
    job.stats = counts(job)
    # Handed to another account meanwhile, the import is that account's to end.
    ImportJob.objects.filter(pk=job.pk, user_id=job.user_id).update(
        state=job.state, stats=job.stats, updated_at=timezone.now()
    )
    return left


UNWRITTEN = [ImportItem.MATCHED, ImportItem.DOUBTFUL]


def _read_whole(item, connector, hidden: set[str]) -> bool:
    """Read a film from TMDB before it is written; ``False`` when it then turns out to be a kind
    the member hides, which is left unplaced as the lookup would have.
    """
    if item.movie is None:
        return True
    read_whole(item.movie, connector=connector)
    if not hidden.intersection(categories_of(item.movie)):
        return True
    item.movie = None
    item.state = ImportItem.UNMATCHED
    item.selected = False
    item.note = str(NOT_SHOWN)
    item.save(update_fields=["movie", "state", "selected", "note", "updated_at"])
    return False


def unwritten(job):
    """The items the member kept that nothing has been done about yet."""
    return job.items.filter(selected=True, state__in=UNWRITTEN)


def started(job) -> bool:
    """Whether any title was written, or failed to be: the import is a record from then on."""
    return job.items.filter(state__in=[*ImportItem.WRITTEN, ImportItem.FAILED]).exists()


def settled(job) -> bool:
    """Whether every title is written, failed or left out: nothing waits on the member."""
    return not job.items.filter(state__in=ImportItem.PENDING).exists()


@transaction.atomic
def _apply_one(user, item, source_key):
    # Held while it is written: a second writer on the same rows skips it, or finds it written.
    still = (
        # A batch read before the import was handed to another account writes nothing.
        ImportItem.objects.filter(
            pk=item.pk, selected=True, state__in=UNWRITTEN, job__user_id=user.pk
        )
        .select_for_update(skip_locked=True)
        .values_list("pk", flat=True)
        .first()
    )
    if still is None:
        return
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
        part = job.writing or job.items.filter(selected=True).count()
        return {"done": max(part - unwritten(job).count(), 0), "total": part}
    return {"done": job.scanned, "total": job.total}


@transaction.atomic
def hand_over(guest, member) -> list[ImportJob]:
    """Give ``member`` the imports of ``guest``, what was written there to be written again here.

    Returns the jobs left with a part to write, for the worker.
    """
    writing = []
    for job in ImportJob.objects.select_for_update().filter(user=guest).order_by("created_at"):
        # Waits for a title being written now, which is then written again too.
        list(job.items.select_for_update().values_list("pk", flat=True))
        job.items.filter(state__in=ImportItem.WRITTEN).update(
            state=ImportItem.MATCHED, selected=True, held="", outcome=""
        )
        job.items.update(listed=False)
        job.lists = [
            {key: value for key, value in draft.items() if key not in ("list", "added")}
            for draft in job.lists
        ]
        job.user = member
        part = unwritten(job).count()
        if part and job.state != ImportJob.SCANNING:
            job.state, job.writing = ImportJob.APPLYING, part
            writing.append(job)
        job.save(update_fields=["user", "lists", "state", "writing", "updated_at"])
    return writing
