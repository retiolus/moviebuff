"""The pages an import is driven from, all under Settings.

Authorisation is the one thing they own: an import is a member's own history.
"""

from __future__ import annotations

import logging
import os
import re

from django.contrib import messages
from django.contrib.auth.decorators import login_required
from django.http import HttpResponse
from django.shortcuts import get_object_or_404, redirect, render
from django.urls import reverse
from django.utils.http import urlencode
from django.utils.translation import get_language
from django.utils.translation import gettext as _
from django.views.decorators.http import require_POST

from imports import decisions, selectors, services, sources, tasks
from imports.forms import UploadForm
from imports.models import ImportItem, ImportJob
from moviebuff.bring_from import page_url, render_page
from moviebuff.catalogues import MOVIE, TV
from moviebuff.guest_access import member_or_guest
from moviebuff.pagination import page_of, paged_render, wants_page_fragment
from moviebuff.viewings import REVIEW_KEPT
from users.guests import acting, is_guest

logger = logging.getLogger(__name__)
EXTENSION = re.compile(r"\.[a-z0-9]{1,5}")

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
    return get_object_or_404(ImportJob, pk=job_id, user=acting(request))


def _file_service(request) -> str | None:
    """The service whose page a file was sent from, for a visitor's guest account to be made."""
    found = sources.source(request.POST.get("source") or "")
    return found.service_key if found is not None and found.uploaded else None


def _job_page(user, job):
    """Where an import is followed: a guest's recap, or the member's review."""
    return redirect("guest_recap_yours") if is_guest(user) else redirect("import_review", job.pk)


def _kind(name: str) -> str:
    extension = os.path.splitext(name)[1].lower()
    return extension if EXTENSION.fullmatch(extension) else "other"


def _refused(request, found, form):
    """Draw the service's page again with why the file was refused, and log it: nothing else is."""
    files = [chosen for key in request.FILES for chosen in request.FILES.getlist(key)]
    # The extension only: an export's file name can carry the member's username.
    kinds = sorted({_kind(chosen.name or "") for chosen in files})
    logger.warning(
        "Import refused: source=%s files=%d kinds=%s bytes=%d reason=%s",
        found.key,
        len(files),
        ",".join(kinds),
        sum(chosen.size for chosen in files),
        " ".join(str(error) for errors in form.errors.values() for error in errors),
    )
    return render_page(request, found.service_key, status=400, upload_form=form)


@member_or_guest(opens=_file_service)
def start(request):
    """Read an uploaded export and send it off to be looked up."""
    if request.method != "POST":
        # An installed app reopened on the address a refused upload left it on.
        if request.user.is_authenticated:
            return redirect(f"{reverse('settings')}?tab=import")
        return redirect("guest_recap")
    user = acting(request)
    form = UploadForm(request.POST, request.FILES)
    found = sources.source(form["source"].value() or "")
    if found is None:
        # Nothing on any page posts a source this server cannot read.
        return redirect(f"{reverse('settings')}?tab=import")
    if not form.is_valid():
        return _refused(request, found, form)
    if blocked := selectors.import_blocked(user):
        messages.error(request, blocked)
        return redirect(page_url(user, found.service_key))

    try:
        job = services.start(
            user,
            form.cleaned_data["source"],
            form.cleaned_data["upload"],
            filename=form.cleaned_data["filename"],
        )
    except services.UnreadableExport as error:
        form.add_error("export", str(error))
        return _refused(request, found, form)

    tasks.queue_scan(job, get_language())
    return _job_page(user, job)


@login_required
def review(request, job_id):
    """Show what the import found and what it wants a decision on, a page of each part at a time."""
    job = _job_of(request, job_id)
    proposal = selectors.review(job)
    appended = wants_page_fragment(request)
    asked = request.GET.get("part")
    if appended and asked in selectors.HALVES:
        shown = [proposal[asked]]
    else:
        shown = [proposal[name] for name in selectors.HALVES]
    for half in shown:
        _page(request, half, appended)
    selectors.draw(job, shown)
    return paged_render(
        request,
        "imports/review.html",
        "imports/components/half.html",
        {
            "job": job,
            **_trail(job),
            "counts": services.counts(job),
            "progress": services.progress(job),
            "ticked": None if appended else services.unwritten(job).count(),
            "left_out": _left_out(job),
            "review_kept": REVIEW_KEPT,
            "half": shown[0],
            "appended": appended,
            "pages": {half.name: half.page.number for half in shown},
            **proposal,
        },
    )


def _page(request, half, appended) -> None:
    """Set the page of a part asked for: appended, that page alone; drawn whole, with all above."""
    half.page, half.more = page_of(
        request, half.units, selectors.REVIEW_PAGE, param=half.name, also={"part": half.name}
    )
    if not appended:
        half.page.object_list = half.units[: half.page.end_index()]
    elif half.page.number != _number(request.GET.get(half.name)):
        # Past the end, from a page left open while rows moved: nothing is appended twice.
        half.page.object_list, half.more = [], ""


def _pages(query, *, more="") -> dict[str, int]:
    """The page past the first each part of the review is at; ``more`` turns one a page further."""
    pages = {name: _number(query.get(name)) or 1 for name in selectors.HALVES}
    if more in pages:
        pages[more] += 1
    return {name: page for name, page in pages.items() if page > 1}


def _review_url(job, pages, anchor="") -> str:
    url = reverse("import_review", args=[job.pk])
    return f"{url}?{urlencode(pages)}{anchor}" if pages else f"{url}{anchor}"


def _find_url(item, pages) -> str:
    url = reverse("import_find", args=[item.pk])
    return f"{url}?{urlencode(pages)}" if pages else url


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


def _numbers(request, name) -> set[int]:
    numbers = (_number(value) for value in request.POST.getlist(name))
    return {number for number in numbers if number is not None}


def _keep_ticked(request, job) -> None:
    """Store the ticks of the rows the form drew: an unticked box sends nothing.

    A page drawn before the form named its rows drew them all.
    """
    shown = _numbers(request, "shown") if "shown" in request.POST else None
    decisions.keep_ticked(job, _numbers(request, "keep"), shown)


@login_required
@require_POST
def confirm(request, job_id):
    """Write what is ticked and not written yet; the import stays open for the rest."""
    job = _job_of(request, job_id)
    if _closed(request, job):
        return redirect("import_review", job_id=job.pk)
    _keep_ticked(request, job)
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
    _keep_ticked(request, job)
    if from_script:
        return render(
            request,
            "imports/components/import_button.html",
            {"ticked": services.unwritten(job).count(), "oob": True},
        )
    pages = _pages(request.POST)
    review = _review_url(job, pages)
    if item := _item_named(job, request.POST.get("find")):
        return redirect(_find_url(item, pages))
    if item := _item_named(job, request.POST.get("leave_out")):
        finished = _leave_out(request, item)
        return redirect(review if finished else _review_url(job, pages, "#import-doubtful"))
    if item := _item_named(job, request.POST.get("take_back")):
        if decisions.take_back(item):
            messages.success(
                request,
                _("“%(title)s” is back among the titles to check.") % {"title": item.title},
            )
        return redirect(_review_url(job, pages, "#import-doubtful"))
    if (more := request.POST.get("more")) in selectors.HALVES:
        return redirect(_review_url(job, _pages(request.POST, more=more), f"#import-{more}-new"))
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


@member_or_guest()
@require_POST
def resume(request, job_id):
    """Set a job going again from wherever it stopped: both steps skip settled items."""
    job = _job_of(request, job_id)
    user = acting(request)
    if job.is_running and not job.is_stalled:
        # Its worker is on it: a second one would write the same rows.
        messages.info(request, _("It is still moving. Nothing was started twice."))
    elif job.state == ImportJob.APPLYING:
        tasks.queue_apply(job, get_language())
    elif job.state == ImportJob.FAILED and (blocked := selectors.import_blocked(user, but=job)):
        messages.error(request, blocked)
    elif job.state in (ImportJob.SCANNING, ImportJob.FAILED):
        tasks.queue_scan(job, get_language())
    return _job_page(user, job)


@login_required
def find(request, item_id):
    """Search this catalogue for the title one row should have matched, as the site's search does.

    The export's year stays on the query only while the words are the export's own.
    """
    item = _own_item(request, item_id)
    pages = _pages(request.GET)
    if _not_pending(request, item):
        return redirect(_review_url(item.job, pages))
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
            "pages": pages,
            "review_url": _review_url(item.job, pages),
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
    pages = _pages(request.POST)
    review = _review_url(item.job, pages)
    if _not_pending(request, item):
        return redirect(review)
    tmdb_id = _number(request.POST.get("tmdb_id", ""))
    if tmdb_id is None:
        messages.error(request, _("That is not a title MovieBuff can open."))
        return redirect(_find_url(item, pages))
    # The picker offers both catalogues; anything else is nothing this server offered.
    kind = request.POST.get("kind", "")
    chosen = services.choose(item, tmdb_id, kind if kind in (MOVIE, TV) else "")
    if chosen is None:
        messages.error(request, _("This title is no longer waiting for you."))
        return redirect(review)
    if not chosen:
        messages.error(request, _("That title could not be read from TMDB. Try again in a moment."))
        return redirect(_find_url(item, pages))
    messages.success(request, _("“%(title)s” is set, and ticked.") % {"title": item.title})
    return redirect(review)


@login_required
@require_POST
def skip(request, item_id):
    """Leave a row out, so the list stops asking about it."""
    item = _own_item(request, item_id)
    if not _not_pending(request, item):
        _leave_out(request, item)
    return redirect(_review_url(item.job, _pages(request.POST)))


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
