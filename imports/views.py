"""The pages an import is driven from, all under Settings.

Authorisation is the one thing they own: an import is a member's own history.
"""

from __future__ import annotations

from django.contrib import messages
from django.contrib.auth.decorators import login_required
from django.http import HttpResponse
from django.shortcuts import get_object_or_404, redirect, render
from django.urls import reverse
from django.utils.translation import get_language
from django.utils.translation import gettext as _
from django.views.decorators.http import require_POST

from imports import decisions, selectors, services, sources, tasks
from imports.forms import UploadForm
from imports.models import ImportItem, ImportJob
from moviebuff.catalogues import MOVIE, TV
from moviebuff.pagination import page_of, paged_render
from moviebuff.viewings import REVIEW_KEPT

# The correction page shows the site's own search page size.
PER_PAGE = 10
# No row number is longer; Python refuses to read a much longer one.
MAX_DIGITS = 18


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
    if blocked := selectors.import_blocked(request.user):
        messages.error(request, blocked)
        return redirect("bring_from", key=found.service_key)

    try:
        job = services.start(
            request.user,
            form.cleaned_data["source"],
            form.cleaned_data["upload"],
            filename=form.cleaned_data["filename"],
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
            "review_kept": REVIEW_KEPT,
            **selectors.review(job),
        },
    )


def _closed(request, job):
    """Say why a job takes no decision now and answer ``True``, or ``False`` when it does."""
    if decisions.is_open(job):
        return False
    if job.state == ImportJob.DONE:
        messages.error(request, _("This import is finished."))
    elif job.state == ImportJob.FAILED:
        messages.error(request, _("This import stopped. Start it again first."))
    else:
        messages.error(request, _("This import is still running."))
    return True


def _number(value) -> int | None:
    """Read a row's number from the form; ``None`` for anything else, digits Python cannot read
    included.
    """
    if value and value.isascii() and value.isdigit() and len(value) <= MAX_DIGITS:
        return int(value)
    return None


def _ticked(request) -> set[int]:
    """The rows the form carries ticked: an unticked box sends nothing."""
    numbers = (_number(value) for value in request.POST.getlist("keep"))
    return {number for number in numbers if number is not None}


@login_required
@require_POST
def confirm(request, job_id):
    """Write what is ticked and not written yet; the import stays open for the rest."""
    job = _job_of(request, job_id)
    if _closed(request, job):
        return redirect("import_review", job_id=job.pk)
    decisions.keep_ticked(job, _ticked(request))
    if not decisions.start_writing(job):
        job.refresh_from_db()
        # A form sent twice finds the import already writing.
        if not _closed(request, job):
            messages.error(request, _("Nothing new is ticked, so there is nothing to import."))
        return redirect("import_review", job_id=job.pk)
    tasks.queue_apply(job, get_language())
    return redirect("import_review", job_id=job.pk)


@login_required
@require_POST
def ticks(request, job_id):
    """Keep the ticks as they are, then do what the button pressed asked.

    Sent on every change when scripts run; without them, by every button of the form.
    """
    job = _job_of(request, job_id)
    from_script = request.headers.get("HX-Request") == "true"
    if _closed(request, job):
        if from_script:
            # The page is stale: reloaded, it says why.
            return HttpResponse(headers={"HX-Refresh": "true"})
        return redirect("import_review", job_id=job.pk)
    decisions.keep_ticked(job, _ticked(request))
    if from_script:
        return HttpResponse(status=204)
    review = reverse("import_review", args=[job.pk])
    if item := _item_named(job, request.POST.get("find")):
        return redirect("import_find", item_id=item.pk)
    if item := _item_named(job, request.POST.get("leave_out")):
        finished = _leave_out(request, item)
        return redirect(review if finished else f"{review}#import-doubtful")
    if item := _item_named(job, request.POST.get("take_back")):
        if decisions.take_back(item):
            messages.success(
                request,
                _("“%(title)s” is back among the titles to check.") % {"title": item.title},
            )
        return redirect(f"{review}#import-doubtful")
    if "away" in request.POST:
        return redirect(f"{reverse('settings')}?tab=import")
    return redirect(review)


def _item_named(job, value):
    number = _number(value)
    return job.items.filter(pk=number).first() if number is not None else None


def _leave_out(request, item) -> bool:
    """Leave a row out and say so; returns whether that ended the import."""
    left, finished = decisions.leave_out(item)
    if finished:
        messages.success(request, _("Nothing else was waiting on you, so the import is finished."))
    elif left:
        messages.success(request, _("“%(title)s” is left out.") % {"title": item.title})
    return finished


@login_required
@require_POST
def finish(request, job_id):
    """End the import: what is not imported yet stays out."""
    job = _job_of(request, job_id)
    if not _closed(request, job) and decisions.finish(job):
        messages.success(request, _("The import is finished."))
    return redirect("import_review", job_id=job.pk)


@login_required
@require_POST
def resume(request, job_id):
    """Set a job going again from wherever it stopped: both steps skip settled items."""
    job = _job_of(request, job_id)
    if job.is_running and not job.is_stalled:
        # Its worker is on it: a second one would write the same rows.
        messages.info(request, _("It is still moving. Nothing was started twice."))
    elif job.state == ImportJob.APPLYING:
        tasks.queue_apply(job, get_language())
    elif job.state == ImportJob.FAILED and (blocked := selectors.import_blocked(request.user)):
        messages.error(request, blocked)
    elif job.state in (ImportJob.SCANNING, ImportJob.FAILED):
        tasks.queue_scan(job, get_language())
    return redirect("import_review", job_id=job.pk)


@login_required
def find(request, item_id):
    """Search this catalogue for the title one row should have matched, as the site's search does.

    The export's year stays on the query only while the words are the export's own.
    """
    item = _own_item(request, item_id)
    if _not_pending(request, item):
        return redirect("import_review", job_id=item.job_id)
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


def _not_pending(request, item) -> bool:
    """Say why a row takes no decision now and answer ``True``, or ``False`` when it does."""
    if _closed(request, item.job):
        return True
    if not item.is_pending:
        messages.error(request, _("This title is no longer waiting for you."))
        return True
    return False


def _own_item(request, item_id) -> ImportItem:
    """Return a row of the member's own imports, or 404."""
    return get_object_or_404(
        ImportItem.objects.select_related("job"), pk=item_id, job__user=request.user
    )


@login_required
@require_POST
def choose(request, item_id):
    """Tie a row to the title the member picked, and tick it."""
    item = _own_item(request, item_id)
    if _not_pending(request, item):
        return redirect("import_review", job_id=item.job_id)
    tmdb_id = _number(request.POST.get("tmdb_id", ""))
    if tmdb_id is None:
        messages.error(request, _("That is not a title MovieBuff can open."))
        return redirect("import_find", item_id=item.pk)
    # The picker offers both catalogues; anything else is nothing this server offered.
    kind = request.POST.get("kind", "")
    chosen = services.choose(item, tmdb_id, kind if kind in (MOVIE, TV) else "")
    if chosen is None:
        messages.error(request, _("This title is no longer waiting for you."))
        return redirect("import_review", job_id=item.job_id)
    if not chosen:
        messages.error(request, _("That title could not be read from TMDB. Try again in a moment."))
        return redirect("import_find", item_id=item.pk)
    messages.success(request, _("“%(title)s” is set, and ticked.") % {"title": item.title})
    return redirect("import_review", job_id=item.job_id)


@login_required
@require_POST
def skip(request, item_id):
    """Leave a row out, so the list stops asking about it."""
    item = _own_item(request, item_id)
    if not _not_pending(request, item):
        _leave_out(request, item)
    return redirect("import_review", job_id=item.job_id)


@login_required
@require_POST
def discard(request, job_id):
    """Throw the whole proposal away, before anything is written: then, it is finished instead."""
    job = _job_of(request, job_id)
    if job.state == ImportJob.APPLYING:
        messages.error(request, _("This import is still running."))
        return redirect("import_review", job_id=job.pk)
    if services.started(job):
        messages.error(request, _("Part of this import is written: finish it instead."))
        return redirect("import_review", job_id=job.pk)
    found = sources.source(job.source)
    job.delete()
    messages.success(request, _("The import was discarded."))
    if found is None:
        return redirect(f"{reverse('settings')}?tab=import")
    return redirect("bring_from", key=found.service_key)
