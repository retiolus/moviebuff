"""The pages an import is driven from, all of them under Settings.

Thin, as views here are: they resolve who is asking, hand the work to
:mod:`imports.services` or to the worker, and render. The one thing they own is
authorisation, and it is the same sentence every time — an import is a member's
own history, and nobody else may read it, correct it, or apply it.
"""

from __future__ import annotations

from django.contrib import messages
from django.contrib.auth.decorators import login_required
from django.shortcuts import get_object_or_404, redirect, render
from django.urls import reverse
from django.utils.translation import get_language
from django.utils.translation import gettext as _
from django.views.decorators.http import require_POST

from imports import selectors, services, sources, tasks
from imports.forms import UploadForm
from imports.models import ImportItem, ImportJob
from moviebuff.catalogues import MOVIE, TV
from moviebuff.pagination import page_of, paged_render

# How many titles the correction page shows before the next screenful is asked
# for. The site's own search reads ten at a time and this is the same list of
# the same things, drawn the same way.
PER_PAGE = 10


def _trail(job) -> dict:
    """The service a job's pages sit under in the breadcrumb, when it is still known."""
    found = sources.source(job.source)
    if found is None:
        return {}
    return {"service_key": found.service_key, "service_name": found.label}


def _left_out(job) -> list[str]:
    """What the job's file held that had nowhere to go, in its source's words."""
    found = sources.source(job.source)
    return found.left_out_lines(job.left_out) if found is not None else []


def _job_of(request, job_id) -> ImportJob:
    """Return the member's own job, or 404. An id is not an access control."""
    return get_object_or_404(ImportJob, pk=job_id, user=request.user)


@login_required
@require_POST
def start(request):
    """Read an uploaded export and send it off to be looked up."""
    form = UploadForm(request.POST, request.FILES)
    found = sources.source(form["source"].value() or "")
    if found is None:
        # Nothing on any page posts a source this server cannot read.
        return redirect(f"{reverse('settings')}?tab=import")
    if not form.is_valid():
        for error in form.errors.values():
            messages.error(request, error[0])
        return redirect("bring_from", key=found.service_key)
    if selectors.unfinished_job(request.user) is not None:
        messages.error(
            request,
            _("Finish or discard the import you already have before starting another."),
        )
        return redirect("bring_from", key=found.service_key)

    upload = form.cleaned_data["export"]
    try:
        job = services.start(
            request.user,
            form.cleaned_data["source"],
            upload,
            filename=upload.name or "",
        )
    except services.UnreadableExport as error:
        messages.error(request, str(error))
        return redirect("bring_from", key=found.service_key)

    tasks.queue_scan(job, get_language())
    return redirect("import_review", job_id=job.pk)


@login_required
def review(request, job_id):
    """Show what the import found, and what it wants a decision on."""
    job = _job_of(request, job_id)
    return render(
        request,
        "imports/review.html",
        {
            "job": job,
            **_trail(job),
            "counts": services.counts(job),
            "progress": services.progress(job),
            "left_out": _left_out(job),
            **selectors.review(job),
        },
    )


@login_required
@require_POST
def confirm(request, job_id):
    """Keep what the member ticked, and write it.

    The ticks are read from what the form carries, never from what is missing
    from it: an unticked box sends nothing at all, so reading it the other way
    round would mean a row could be ticked and never unticked again.
    """
    job = _job_of(request, job_id)
    if job.is_running:
        messages.error(request, _("This import is still running."))
        return redirect("import_review", job_id=job.pk)

    kept = {int(value) for value in request.POST.getlist("keep") if value.isdigit()}
    rows = job.items.exclude(state__in=[ImportItem.UNMATCHED, ImportItem.APPLIED])
    rows.filter(pk__in=kept).update(selected=True)
    rows.exclude(pk__in=kept).update(selected=False)

    if not job.items.filter(selected=True).exists():
        messages.error(request, _("Nothing is ticked, so there is nothing to import."))
        return redirect("import_review", job_id=job.pk)

    tasks.queue_apply(job, get_language())
    return redirect("import_review", job_id=job.pk)


@login_required
@require_POST
def resume(request, job_id):
    """Set a job going again from wherever it stopped.

    A worker killed mid-batch — a deploy, a restart, a broker that dropped the
    queue — leaves a job saying it is working with nothing working on it. Both
    steps skip what is already settled, so starting them again is free and safe,
    and it is the one thing a member stuck on that page needs to be able to do.
    """
    job = _job_of(request, job_id)
    if job.state == ImportJob.APPLYING:
        tasks.queue_apply(job, get_language())
    elif job.state in (ImportJob.SCANNING, ImportJob.FAILED):
        tasks.queue_scan(job, get_language())
    return redirect("import_review", job_id=job.pk)


@login_required
def find(request, item_id):
    """Search this catalogue for the title one row should have matched.

    Where an unticked row is put right. It searches the same way the site's own
    search does — the member types what they remember, not what the export said
    — and picking a result catalogues the title and ties the row to it.

    The year the export gave is kept on the question only while the words are
    still the export's own. It is what the scan searched with, and a page that
    dropped it would fail to offer the very title the scan had found; the moment
    the member types something else, the year is theirs to have changed too.
    """
    item = get_object_or_404(
        ImportItem.objects.select_related("job"), pk=item_id, job__user=request.user
    )
    query = (request.GET.get("q") or item.title).strip()
    year = item.year if query.casefold() == (item.title or "").strip().casefold() else None
    results = services.candidates(item, query, year=year) if query else []
    page_obj, next_page_url = page_of(request, results, PER_PAGE)
    return paged_render(
        request,
        "imports/find.html",
        "imports/components/find_result_rows.html",
        {
            "item": item,
            "job": item.job,
            **_trail(item.job),
            "query": query,
            "page_obj": page_obj,
            "next_page_url": next_page_url,
        },
    )


@login_required
@require_POST
def choose(request, item_id):
    """Tie a row to the title the member picked, and tick it."""
    item = get_object_or_404(
        ImportItem.objects.select_related("job"), pk=item_id, job__user=request.user
    )
    tmdb_id = request.POST.get("tmdb_id", "")
    if not tmdb_id.isdigit():
        messages.error(request, _("That is not a title this server can open."))
        return redirect("import_find", item_id=item.pk)
    # The picker offers both catalogues, so which of the two was picked comes
    # back with it; anything else is nothing this server offered.
    kind = request.POST.get("kind", "")
    if not services.choose(item, int(tmdb_id), kind if kind in (MOVIE, TV) else ""):
        messages.error(request, _("That title could not be read from TMDB. Try again in a moment."))
        return redirect("import_find", item_id=item.pk)
    messages.success(request, _("“%(title)s” is set, and ticked.") % {"title": item.title})
    return redirect("import_review", job_id=item.job_id)


@login_required
@require_POST
def skip(request, item_id):
    """Leave a row out for good, so the list stops asking about it."""
    item = get_object_or_404(ImportItem, pk=item_id, job__user=request.user)
    ImportItem.objects.filter(pk=item.pk).update(
        selected=False, state=ImportItem.UNMATCHED, note=_("Left out.")
    )
    return redirect("import_review", job_id=item.job_id)


@login_required
@require_POST
def discard(request, job_id):
    """Throw the whole proposal away. Nothing it wrote is undone by this."""
    job = _job_of(request, job_id)
    found = sources.source(job.source)
    job.delete()
    messages.success(request, _("The import was discarded."))
    if found is None:
        return redirect(f"{reverse('settings')}?tab=import")
    return redirect("bring_from", key=found.service_key)
