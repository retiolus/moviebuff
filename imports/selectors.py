"""Read queries over an import, and the shape the review page is drawn from.

Grouped here, not in the template: a template that groups queries in a loop.
"""

from __future__ import annotations

from dataclasses import dataclass, field

from django.utils import formats, timezone
from django.utils.translation import gettext as _

from imports.models import ImportItem, ImportJob
from imports.sources import sources
from lists.models import List
from moviebuff.catalogues import MOVIE
from moviebuff.service_tiles import Tile


@dataclass
class SeriesGroup:
    """One series and the rows proposed under it; ``show`` is ``None`` for rows nothing was found
    for.
    """

    show: object = None
    title: str = ""
    rows: list = field(default_factory=list)

    @property
    def key(self):
        return self.show.pk if self.show else f"?{self.title}"


@dataclass
class Half:
    """One side of the review page: the films and the series it holds."""

    movies: list = field(default_factory=list)
    series: list = field(default_factory=list)

    @property
    def total(self) -> int:
        return len(self.movies) + sum(len(group.rows) for group in self.series)

    def __bool__(self) -> bool:
        return self.total > 0


def review(job) -> dict:
    """Return the proposal as the page draws it: what needs a decision first."""
    rows = list(job.items.select_related("movie", "show", "season").order_by("kind", "title", "pk"))
    doubtful = Half()
    ready = Half()
    for row in rows:
        _place(row, doubtful if row.needs_review else ready)
    for half in (doubtful, ready):
        half.series.sort(key=lambda group: (group.title or "").casefold())
    return {
        "doubtful": doubtful,
        "ready": ready,
        # A finished import's result is drawn the same way so a member can still read it.
        "written": _half_of(rows, ImportItem.APPLIED),
        "kept_as_is": _half_of(rows, ImportItem.UNCHANGED),
        "failed": [row for row in rows if row.state == ImportItem.FAILED],
        "made_lists": made_lists(job),
    }


def _half_of(rows, state) -> Half:
    half = Half()
    for row in rows:
        if row.state == state:
            _place(row, half)
    half.series.sort(key=lambda group: (group.title or "").casefold())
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


def _place(row, half):
    if row.kind == MOVIE:
        half.movies.append(row)
        return
    group = _group_for(row, half)
    group.rows.append(row)


def _group_for(row, half) -> SeriesGroup:
    """Return the group this row belongs under, making it the first time.

    Unmatched rows are named by the source's title, which keeps two cours of one anime apart.
    """
    wanted = row.show.pk if row.show_id else f"?{row.title}"
    for group in half.series:
        if group.key == wanted:
            return group
    group = SeriesGroup(
        show=row.show,
        title=row.show.title if row.show_id else row.title,
    )
    half.series.append(group)
    return group


def unfinished_job(user):
    """Return the import a member has on the go, if any: one at a time, scans pay for each other's
    TMDB calls.
    """
    return (
        user.import_jobs.exclude(state__in=[ImportJob.DONE, ImportJob.FAILED])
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


def tiles(user) -> list[Tile]:
    """Return one tile per service a history can be brought from, in picker order, with the last
    import's outcome.
    """
    latest = latest_jobs(user)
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
        Tile(key=tile.key, name=tile.name, line=_job_line(newest.get(key)))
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
