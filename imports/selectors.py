"""Read queries over an import, and the shape the review page is drawn from.

Grouped here, not in the template: a template that groups queries in a loop.
"""

from __future__ import annotations

from dataclasses import dataclass, field

from django.core.paginator import Page
from django.db.models import Count, Q
from django.utils import formats, timezone
from django.utils.translation import gettext as _

from imports.models import ImportItem, ImportJob, PlexSignIn
from imports.sources import sources
from lists.models import List
from moviebuff.catalogues import MOVIE
from moviebuff.service_tiles import Tile
from users.guests import is_guest

# Titles, or whole series, drawn at a time in each part of the review.
REVIEW_PAGE = 50


@dataclass
class SeriesGroup:
    """One series and the rows proposed under it; ``show`` is ``None`` for rows nothing was found
    for.
    """

    title: str = ""
    pks: list = field(default_factory=list)
    rows: list = field(default_factory=list)

    @property
    def show(self):
        return self.rows[0].show if self.rows and self.rows[0].show_id else None


@dataclass
class Half:
    """One part of the review page: its films and series, and the page of them drawn.

    A page never splits a series: a film or a whole series counts as one.
    """

    name: str
    movies: list = field(default_factory=list)
    series: list = field(default_factory=list)
    page: Page | None = None
    more: str = ""

    @property
    def total(self) -> int:
        return len(self.movies) + sum(len(group.pks) for group in self.series)

    def __bool__(self) -> bool:
        return self.total > 0

    @property
    def units(self) -> list:
        return [*self.movies, *self.series]

    @property
    def page_movies(self) -> list:
        return [unit for unit in self.page if not isinstance(unit, SeriesGroup)]

    @property
    def page_series(self) -> list:
        return [unit for unit in self.page if isinstance(unit, SeriesGroup)]

    @property
    def opens_series(self) -> bool:
        """Whether this page holds the first series, which the heading goes above."""
        series = self.page_series
        return bool(series) and series[0] is self.series[0]

    @property
    def first_new(self) -> int | None:
        """The first row this page adds to those above it, where a reader of it comes back to."""
        if self.page.number == 1:
            return None
        unit = self.units[self.page.start_index() - 1]
        return unit.pks[0] if isinstance(unit, SeriesGroup) else unit

    @property
    def readonly(self) -> bool:
        return self.name not in HALVES[:2]


DOUBTFUL = (ImportItem.DOUBTFUL, ImportItem.UNMATCHED)
# The parts of the review, each paged under its own name; the first two take ticks.
HALVES = ("doubtful", "ready", "failed", "written", "kept_as_is", "set_aside")


def review(job) -> dict:
    """Return the proposal as the page draws it: what needs a decision first, then what is done.

    Only which row goes where is read here; ``draw`` reads the rows of the pages shown.
    Once the import is finished, what was neither written nor failed counts as left out.
    """
    rows = list(
        job.items.order_by("kind", "title", "pk").values_list(
            "pk", "kind", "state", "title", "show_id", "show__title", named=True
        )
    )
    finished = job.state == ImportJob.DONE
    aside = (ImportItem.LEFT_OUT, *ImportItem.PENDING) if finished else (ImportItem.LEFT_OUT,)
    halves = {
        "doubtful": () if finished else DOUBTFUL,
        "ready": () if finished else (ImportItem.MATCHED,),
        "failed": (ImportItem.FAILED,),
        "written": (ImportItem.APPLIED,),
        "kept_as_is": (ImportItem.UNCHANGED,),
        "set_aside": aside,
    }
    proposal = {name: _half_of(rows, name, *states) for name, states in halves.items()}
    return {
        **proposal,
        # Something was written: the import ends by finishing it, no longer by discarding it.
        "written_any": bool(proposal["written"] or proposal["kept_as_is"] or proposal["failed"]),
        "made_lists": made_lists(job),
    }


def draw(job, halves) -> None:
    """Read the rows of the pages the halves show, in one query."""
    drawn = [half for half in halves if half.page is not None]
    wanted = [
        pk
        for half in drawn
        for unit in half.page
        for pk in (unit.pks if isinstance(unit, SeriesGroup) else [unit])
    ]
    found = job.items.select_related("movie", "show", "season").in_bulk(wanted)
    for half in drawn:
        # A row taken away between the two reads is left out of the page, not a crash.
        page = [_filled(unit, found) for unit in half.page]
        half.page.object_list = [unit for unit in page if unit is not None]


def _filled(unit, found):
    if not isinstance(unit, SeriesGroup):
        return found.get(unit)
    unit.rows = [found[pk] for pk in unit.pks if pk in found]
    return unit if unit.rows else None


def _half_of(rows, name, *states) -> Half:
    half = Half(name)
    groups: dict = {}
    for row in rows:
        if row.state not in states:
            continue
        if row.kind == MOVIE:
            half.movies.append(row.pk)
            continue
        # Unmatched rows are named by the source's title, which keeps two cours of one anime apart.
        key = row.show_id or f"?{row.title}"
        if key not in groups:
            groups[key] = SeriesGroup(title=row.show__title if row.show_id else row.title)
        groups[key].pks.append(row.pk)
    half.series = sorted(groups.values(), key=lambda group: (group.title or "").casefold())
    return half


def made_lists(job) -> list[dict]:
    """Return the lists the import made or added to, with what each had to leave out."""
    drafts = [draft for draft in job.lists or [] if draft.get("list")]
    held = List.objects.filter(owner=job.user, pk__in=[draft["list"] for draft in drafts])
    by_pk = {lst.pk: lst for lst in held}
    return [
        {"list": by_pk[draft["list"]], "skipped": draft.get("skipped", 0)}
        for draft in drafts
        if draft["list"] in by_pk
    ]


def unfinished_job(user):
    """Return the import a member has on the go, if any: one at a time, scans pay for each other's
    TMDB calls.
    """
    return (
        user.import_jobs.exclude(state__in=[ImportJob.DONE, ImportJob.FAILED])
        .order_by("-created_at", "-pk")
        .first()
    )


def open_import(user) -> ImportJob | None:
    """Return the member's import waiting on them or writing a part, its rows counted by what is
    left to do.
    """

    def rows(*states):
        return Count("items", filter=Q(items__state__in=states))

    return (
        user.import_jobs.filter(state__in=[ImportJob.REVIEW, ImportJob.APPLYING])
        .annotate(
            imported=rows(*ImportItem.WRITTEN),
            ready=rows(ImportItem.MATCHED),
            to_check=rows(ImportItem.DOUBTFUL, ImportItem.UNMATCHED),
            set_aside=rows(ImportItem.LEFT_OUT),
            # Something was written: the import ends by finishing it, no longer by discarding it.
            started=rows(*ImportItem.WRITTEN, ImportItem.FAILED),
        )
        .order_by("-created_at", "-pk")
        .first()
    )


def latest_jobs(user) -> dict[str, ImportJob]:
    """Return the member's most recent import of each source, keyed by source."""
    newest = user.import_jobs.order_by("source", "-created_at", "-pk").distinct("source")
    return {job.source: job for job in newest}


def latest_job_of(user, sources) -> ImportJob | None:
    """Return the member's most recent import of any of ``sources``."""
    keys = [source.key for source in sources]
    return user.import_jobs.filter(source__in=keys).order_by("-created_at", "-pk").first()


def tiles(user, *, href=None) -> list[Tile]:
    """Return one tile per service a history can be brought from, in picker order, with the last
    import's outcome; ``user`` is ``None`` for a visitor, whose tiles lead where ``href`` says.
    """
    latest = latest_jobs(user) if user is not None else {}
    found: dict[str, Tile] = {}
    newest: dict[str, ImportJob] = {}
    for source in sources():
        key = source.service_key
        if key not in found:
            found[key] = Tile(key=key, name=str(source.label))
        job = latest.get(source.key)
        if job is not None and (key not in newest or job.created_at > newest[key].created_at):
            newest[key] = job
    return [
        Tile(
            key=tile.key,
            name=tile.name,
            line=_job_line(newest.get(key)),
            href=href(key) if href is not None else "",
        )
        for key, tile in found.items()
    ]


def _job_line(job) -> str:
    if job is None:
        return ""
    if job.state == ImportJob.DONE:
        day = formats.date_format(timezone.localtime(job.updated_at), "DATE_FORMAT")
        return _("Imported on %(day)s") % {"day": day}
    if job.state == ImportJob.FAILED:
        return _("The last import stopped")
    if job.state == ImportJob.REVIEW:
        return _("Waiting for you")
    return _("In progress")


def plex_sign_in(user) -> PlexSignIn | None:
    """Return the member's sign-in to Plex, if one has been opened."""
    return PlexSignIn.objects.filter(user=user).first()


def import_blocked(user, *, but=None) -> str:
    """Say why the member cannot start an import now, or return an empty string.

    ``but`` is a job of theirs being started again, which does not stand in its own way.
    """
    if unfinished_job(user) is not None:
        return _("Finish or discard the import you already have before starting another.")
    # One history per try: what is read off a server is written without a review.
    others = user.import_jobs.exclude(pk=getattr(but, "pk", None))
    if is_guest(user) and others.exists():
        return _("Your history is already here.")
    sign_in = plex_sign_in(user)
    if sign_in is not None and sign_in.is_reading:
        return _("Your Plex is being read. Its import comes first.")
    return ""
