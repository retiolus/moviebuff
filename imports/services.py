"""Reading a file into a proposal, and turning an approved proposal into entries.

Three steps, and a member between each pair of them:

``start`` reads the uploaded file and files one :class:`~imports.models.ImportItem`
per title. ``scan`` looks every one of them up and says how sure it is. ``apply``
writes the ones the member kept.

The rule the writes obey, and the reason an import is safe to run on an account
that is already full: **complete, never replace.** A grade already given is kept
over the one arriving. A review already written is kept. A date already on a
viewing stands. A shelf the member set by hand stays where they put it. An import
fills gaps, and what somebody typed here outranks what a file from elsewhere says
about them — anything else would make running one a risk rather than a
convenience.

Everything written here is a record, not an announcement: it happens inside
:func:`fedi.backfill.backfilling`, so the notes exist, the account shows them,
and nobody's feed is flooded with a decade of viewings. See that module.
"""

from __future__ import annotations

import requests
from django.conf import settings
from django.db import transaction
from django.db.models import Count
from django.utils.translation import gettext_lazy as _
from django.utils.translation import ngettext

from connectors.tmdb_connector import TMDbConnector
from fedi.backfill import backfilling
from imports.matching import Matcher
from imports.models import ImportItem, ImportJob
from imports.sources import DROPPED, WATCHED, WATCHING, WATCHLIST, Entry, source
from moviebuff.catalogues import MOVIE, TV
from moviebuff.viewing_dates import Precision, start_of
from moviebuff.visibility import default_for
from movies.models import Watched, Watchlist
from movies.selectors import logged_entry
from movies.services import catalogue_movie
from movies.utils import tmdb_poster_url
from tv.models import TvEpisode, TvProgress, TvSeason, TvShow, TvWatch, TvWatchlist
from tv.services import (
    ensure_season,
    ensure_show,
    last_episode_seen,
    released_episodes_under,
    set_progress,
    set_watched,
    set_watchlist,
    tick_episodes,
)

# How long a review may be, per model. A source is free to hand over more than
# either column holds, and the two do not agree.
MOVIE_REVIEW_LIMIT = 500
TV_REVIEW_LIMIT = 2000


class UnreadableExport(Exception):
    """The file is not the export it was said to be."""


# --- 1. Reading the file ----------------------------------------------------


def start(user, source_key: str, fileobj, *, filename: str = "") -> ImportJob:
    """Read an uploaded export and file the proposal it becomes.

    Raises :class:`UnreadableExport` when the file is not what the member picked
    it as, which is the common mistake and deserves a sentence rather than a
    stack trace: they downloaded the wrong thing, or unpacked what should have
    stayed zipped.
    """
    reader = source(source_key)
    if reader is None:
        raise UnreadableExport(_("That is not a source this server can read."))
    entries = reader.entries(fileobj)
    if entries is None:
        raise UnreadableExport(
            _("That file is not a %(source)s export.") % {"source": reader.label}
        )
    if not entries:
        raise UnreadableExport(_("That export holds nothing to import."))
    with transaction.atomic():
        job = ImportJob.objects.create(
            user=user, source=source_key, filename=filename[:255], total=len(entries)
        )
        ImportItem.objects.bulk_create(_items(job, entries))
    return job


def _items(job, entries):
    """Turn the entries into rows, keeping the first of any the source repeats."""
    seen = set()
    for entry in entries:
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
            shelf=entry.shelf,
            rating=entry.rating,
            review=entry.review,
            watched_date=entry.watched_date,
            rewatch=entry.rewatch,
            episodes_watched=entry.episodes_watched,
            episodes_total=entry.episodes_total,
            season_number=entry.season_number,
            episode_numbers=list(entry.episode_numbers),
            state=ImportItem.UNMATCHED,
        )


# --- 2. Looking every title up ----------------------------------------------


def scan(job, *, matcher=None, limit=None) -> int:
    """Look up the titles still unsettled, and return how many are left after.

    One item at a time, each saved as it is settled, so a job interrupted
    half-way — a worker restarted, a deploy, a member closing the tab — carries
    on from where it stopped instead of starting over. ``limit`` is what makes
    that interruption cheap: the caller works through a job a batch at a time,
    and a run that dies loses one batch rather than an afternoon.

    Nothing here touches the member's account; it only decides what the review
    page will offer.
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
    job.stats = counts(job)
    # Only finished when nothing is left. A batch that ends with more to do
    # leaves the job scanning, which is what the page is already saying.
    if not left:
        job.state = ImportJob.REVIEW
        job.scanned = job.total
    job.save(update_fields=["state", "stats", "scanned", "updated_at"])
    return left


def _unsettled(job):
    """The items nothing has been decided about yet, in the page's order."""
    return job.items.filter(state=ImportItem.UNMATCHED, movie=None, show=None, note="")


def _scan_one(item, matcher):
    try:
        match = matcher.match(_entry_of(item))
    except Exception as error:  # noqa: BLE001 - one bad title must not stop a list
        # A title that breaks the lookup is one title the member confirms by
        # hand, not a job that dies at the fortieth of six hundred.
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
        # What a row is, is what it turned out to be. The source's word for it
        # was where the lookup started, not the last word: Letterboxd files
        # everything as a film, and a series a member logged there is a series
        # here — on the review page, on the correction page, and when it is
        # written.
        item.kind = MOVIE if match.movie else TV
    if not match.found:
        item.state = ImportItem.UNMATCHED
        item.selected = False
        # Always a word, even when the matcher had none: an empty note on an
        # unmatched row reads as "never looked at" to the batch loop, and the
        # scan would come back to it for ever.
        item.note = item.note or str(_("Nothing here answers to this title."))
    else:
        item.state = ImportItem.MATCHED if match.certain else ImportItem.DOUBTFUL
        # Sure of it, so it is ticked and the member only has to look at what is
        # not. Anything less arrives unticked: agreeing to a guess is their act.
        item.selected = match.certain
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
        shelf=item.shelf,
        rating=item.rating,
        review=item.review,
        watched_date=item.watched_date,
        rewatch=item.rewatch,
        episodes_watched=item.episodes_watched,
        episodes_total=item.episodes_total,
        season_number=item.season_number,
        episode_numbers=tuple(item.episode_numbers or ()),
    )


# --- Putting a row right by hand --------------------------------------------


def candidates(item, query: str, *, year=None) -> list[dict]:
    """Return what this catalogue offers for a row the member is correcting.

    Both of TMDB's catalogues, the row's own kind first, because the kind is
    exactly what a row being corrected may have wrong: a Letterboxd export files
    a series as a film, and a picker that only offers films is a page where that
    row can never be put right.

    ``year`` is what the export said, and is dropped as soon as it finds
    nothing — a wrong year in a file must not empty the page. Never raises: a
    search that could not be run is an empty list and a page that still works.
    """
    connector = TMDbConnector(api_key=settings.TMDB_API_KEY)
    kinds = (MOVIE, TV) if item.is_movie else (TV, MOVIE)
    found = []
    for kind in kinds:
        found.extend(_offer(connector, query, year, kind))
    return [_candidate(result, result["media_type"] == MOVIE) for result in found]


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
    """Tie a row to the title the member picked, cataloguing it if need be.

    The one place a match is set by a person rather than worked out, and the
    reason a doubtful row is worth showing at all. The kind is theirs to correct
    as well, since the export may have had it wrong; unsaid, the row keeps the
    one it has. Says whether it could be done: the title still has to be read
    from TMDB, which can be out.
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
        # Set on the series, not on the season the scan had guessed at: the
        # member is answering "which series is this", and a season number
        # carried over from a wrong series would name a season of the right one.
        item.movie, item.show, item.season = None, show, None
    item.kind = kind
    # The offset belonged to the season the scan had guessed at; on a title the
    # member picked themselves it would name a stretch of the wrong series.
    item.episode_offset = 0
    item.state = ImportItem.MATCHED
    item.selected = True
    item.note = ""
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
            "updated_at",
        ]
    )
    return True


# --- 3. Writing what the member kept ----------------------------------------


def apply(job, *, limit=None) -> int:
    """Write the items the member ticked, filling gaps and replacing nothing.

    Batched and resumable for the same reason the scan is: every item written is
    marked as written, so a run cut short carries on rather than starting over.
    Returns how many are left after this batch.

    Every write happens as a backfill, so each entry becomes a note the account
    serves and none of them is delivered — see :mod:`fedi.backfill`.
    """
    _mark(job, ImportJob.APPLYING)
    rows = _unwritten(job).select_related("movie", "show", "season")
    with backfilling():
        for item in list(rows[:limit] if limit else rows):
            _apply_one(job.user, item, job.source)
    left = _unwritten(job).count()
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
        with transaction.atomic():
            wrote = _write(user, item, source_key)
    except Exception as error:  # noqa: BLE001 - one bad row must not stop a list
        item.state = ImportItem.FAILED
        item.outcome = str(error)[:255]
    else:
        item.state = ImportItem.APPLIED if wrote else ImportItem.UNCHANGED
        item.outcome = str(wrote or _("Already on your account."))[:255]
    item.save(update_fields=["state", "outcome", "updated_at"])


def _write(user, item, source_key):
    """Write one item, returning what it did or ``""`` if it had nothing to add."""
    subject = item.subject
    if subject is None:
        return ""
    if isinstance(subject, TvShow | TvSeason | TvEpisode):
        return _write_tv(user, item, subject)
    return _write_movie(user, item, subject, source_key)


# --- Films ------------------------------------------------------------------


def _write_movie(user, item, movie, source_key):
    if item.shelf == WATCHLIST:
        # Indexed rather than unpacked: ``_`` is gettext in this module, and
        # binding it here would make it a local for the whole function.
        created = not Watchlist.objects.live().filter(user=user, movie=movie).exists()
        if created:
            Watchlist.objects.create(user=user, movie=movie, visibility=default_for(user))
        return _("Added to your watchlist.") if created else ""
    if item.shelf != WATCHED:
        # A film has no "watching" and no "dropped" here. Leaving it alone is
        # better than quietly inventing a shelf for it.
        return ""
    entry = logged_entry(movie, user)
    if entry is None:
        Watched.objects.create(
            user=user,
            movie=movie,
            **_dated(item.watched_date),
            rating=item.rating,
            review=(item.review or "")[:MOVIE_REVIEW_LIMIT],
            source=source_key,
            source_ref=item.source_ref,
            visibility=default_for(user),
        )
        return _("Logged as watched.")
    return _fill_in(entry, item, source_key, limit=MOVIE_REVIEW_LIMIT)


def _fill_in(entry, item, source_key, *, limit):
    """Add to a viewing the member already has, without touching what is there."""
    filled = []
    if entry.rating is None and item.rating is not None:
        entry.rating = item.rating
        filled.append("rating")
    if not entry.review and item.review:
        entry.review = item.review[:limit]
        filled.append("review")
    if not filled:
        return ""
    entry.save(update_fields=[*filled, *_claim(entry, item, source_key)])
    if len(filled) == 2:
        return _("Added the rating and the review you had not recorded.")
    if "rating" in filled:
        return _("Added the rating you had not recorded.")
    return _("Added the review you had not recorded.")


def _claim(entry, item, source_key):
    """Name the import on a viewing logged here, but only if nothing else has.

    What it buys is the second run: the reference is what makes reading the same
    export again land on this row rather than beside it.
    """
    if entry.source_ref:
        return []
    entry.source = source_key
    entry.source_ref = item.source_ref
    return ["source", "source_ref"]


# --- Series -----------------------------------------------------------------


def _write_tv(user, item, subject):
    if item.shelf == WATCHED:
        return _write_watched(user, item, subject)
    # A media server's season short of played through claims no shelf, and says how
    # far it got. Same writing: what counts is what ends up seen of TMDB's season.
    if not item.shelf and item.episodes_watched and isinstance(subject, TvSeason):
        return _write_watched(user, item, subject)
    if item.shelf not in (WATCHLIST, WATCHING, DROPPED):
        return ""

    done = []
    if item.shelf in (WATCHING, DROPPED):
        # How far they got is real, and the list is the only place it is written
        # down. A series dropped at nineteen of twenty-six keeps those nineteen,
        # so the progress reads what happened rather than nothing at all.
        seen = _watched_under(subject, item)
        if seen:
            ticked = tick_episodes(user, seen, **_dated(item.watched_date))
            if ticked:
                done.append(_ticked_off(len(ticked)))
    # A standing the member set by hand is theirs. A list saying "dropped" about
    # a series they have since marked watched does not get to move it. An episode
    # holds neither standing, so a row naming one leaves only its tick behind.
    if not isinstance(subject, TvEpisode) and _put_on_shelf(user, subject, item.shelf):
        done.insert(0, _("Put on your shelf."))
    return " ".join(str(line) for line in done)


def _write_watched(user, item, subject):
    """Write a row saying these were watched: a viewing, if it is about all of it."""
    seen = _watched_under(subject, item)
    dated = _dated(item.watched_date)
    if isinstance(subject, TvSeason):
        if not seen and (item.episode_numbers or item.episode_offset or not item.shelf):
            # It named episodes this season does not hold, or only said how far it got,
            # which is not the same as saying it was watched: set_watched would read
            # nothing to tick as taking their word for the whole season.
            return ""
        if seen:
            ticked = tick_episodes(user, seen, **dated)
            if _finished(user, subject):
                # The viewing speaks for all of it, whichever row got here last.
                seen = list(subject.episodes.filter(pk__in=_ticks_in(user, subject)))
                last = last_episode_seen(user, subject)
                dated = {
                    "watched_date": last,
                    "watched_precision": Precision.DAY if last else Precision.UNKNOWN,
                }
            elif item.rating is None and not item.review:
                # Watched all of itself is not all of a season TMDB files several of a
                # source's under, and the note a viewing raises would say "Season 1" to
                # everybody. So it stays ticks, unless it has a grade or a review to
                # put somewhere, until the row that leaves nothing unseen.
                return _ticked_off(len(ticked)) if ticked else ""
    set_watched(
        user,
        subject,
        episodes_watched=seen,
        **dated,
        rating=item.rating,
        review=(item.review or "")[:TV_REVIEW_LIMIT],
        fill_only=True,
    )
    return _("Logged as watched.")


def _finished(user, season) -> bool:
    """Whether a member has seen everything of a season that has come out.

    An episode numbered 0 is out of the run a source counts from one, as a special is.
    """
    if season.episode_count > season.episodes.count():
        return False
    aired = {
        episode.pk for episode in released_episodes_under(season) if episode.episode_number > 0
    }
    return bool(aired) and not aired - set(_ticks_in(user, season))


def _ticks_in(user, season):
    return TvWatch.objects.filter(user=user, episode__season=season).values_list(
        "episode_id", flat=True
    )


def _ticked_off(count) -> str:
    return ngettext("Ticked off %(count)s episode.", "Ticked off %(count)s episodes.", count) % {
        "count": count
    }


def _put_on_shelf(user, subject, shelf) -> bool:
    """File the list's standing on whichever axis it belongs to, if that axis is free.

    The two are independent — see :class:`tv.models.TvWatchlist` against
    :class:`tv.models.TvProgress` — so a list saying "I mean to watch this" and a
    standing the member already reached are not in competition, and each is left
    alone only by a row of its own kind.

    On the fact axis it is a standing the member *typed* that stops this, not a
    counted one. A list saying "dropped at nineteen of twenty-six" states both
    things at once, and ticking those nineteen leaves a counted "under way" behind
    that would otherwise refuse the very word the same row came to record.
    """
    field = "show" if isinstance(subject, TvShow) else "season"
    if shelf == WATCHLIST:
        if TvWatchlist.objects.live().filter(user=user, **{field: subject}).exists():
            return False
        set_watchlist(user, subject)
        return True
    if TvProgress.objects.live().filter(user=user, derived=False, **{field: subject}).exists():
        return False
    set_progress(user, subject, shelf)
    return True


def _watched_under(subject, item):
    """Return the episodes of ``subject`` this row says were seen.

    Named ones where the source named them, and the first so many otherwise. Only
    a season can be answered by name — the numbers a source hands over are the
    season's own, and the same figures under a series would name one episode in
    every season of it. They count from where the row starts inside the season.
    """
    if item.episode_numbers and isinstance(subject, TvSeason):
        numbers = [number + item.episode_offset for number in item.episode_numbers]
        window = subject.episodes.filter(episode_number__in=numbers)
        return list(window.order_by("episode_number"))
    return _episodes_under(subject, item.episodes_watched, item.episode_offset)


def _episodes_under(subject, count, offset=0):
    """Return ``count`` episodes of a subject, from ``offset``, in airing order.

    What lets a series import as more than a standing: MyAnimeList says how far a
    member got, and ticking exactly that many episodes is what makes the progress
    bar read what they actually watched rather than all or nothing.

    ``offset`` is where the entry starts inside the season, and it is what tells
    two cours apart. A list numbers each cour from one; TMDB numbers the season
    straight through; so a season is often two rows here, and without the offset
    both of them would tick its first episodes and the second cour would go
    unrecorded. Only a season is offset — a row naming a whole series names all
    of it, from the beginning.

    A season's episodes are already catalogued — the matcher opened it to resolve
    the season. A show's are not, so its seasons are opened here, in order, until
    the count is used up: a member who stopped four seasons in costs four calls,
    not one per season the series ever had.
    """
    if not count:
        return []
    if isinstance(subject, TvSeason):
        window = subject.episodes.order_by("episode_number")[offset : offset + count]
        return list(window)
    if not isinstance(subject, TvShow):
        return []
    found = []
    # Specials are numbered outside the run a list counts, so season 0 is skipped.
    for season in subject.seasons.filter(season_number__gt=0).order_by("season_number"):
        if len(found) >= count:
            break
        opened = ensure_season(subject, season.season_number) or season
        found.extend(opened.episodes.order_by("episode_number")[: count - len(found)])
    return found


# --- Shared -----------------------------------------------------------------


def _dated(day) -> dict:
    """Turn the day a source gave into the date a viewing is stored with.

    A source that gave no day — which is most of a MyAnimeList list, where 194 of
    206 entries carry none — leaves the viewing undated: the member did watch it,
    and nobody knows when.
    """
    if day is None:
        return {"watched_date": None, "watched_precision": Precision.UNKNOWN}
    return {"watched_date": start_of(day, Precision.DAY), "watched_precision": Precision.DAY}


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
    """How far the step now running has got, in the words the page shows.

    A page that says only "working…" is a page somebody cannot tell apart from a
    page that has stopped — which is the whole reason the job can be restarted
    from it. So both long steps report a figure, not just a spinner.
    """
    if job.state == ImportJob.APPLYING:
        kept = job.items.filter(selected=True).count()
        return {"done": kept - _unwritten(job).count(), "total": kept}
    return {"done": job.scanned, "total": job.total}
