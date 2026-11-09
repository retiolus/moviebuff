"""Asking for an archive of one's data, and fetching it."""

from __future__ import annotations

from django.contrib import messages
from django.contrib.auth.decorators import login_required
from django.http import FileResponse, Http404
from django.shortcuts import redirect, render
from django.utils import timezone
from django.utils.formats import date_format
from django.utils.translation import gettext as _
from django.views.decorators.cache import never_cache
from django.views.decorators.http import require_http_methods

from moviebuff.logs import log_evt

from .models import EXPORT_KEPT_FOR
from .services_exports import (
    ask_for_export,
    expires_at,
    fail,
    is_available,
    latest_export,
    next_export_at,
)
from .tasks import build_data_export

NONE, PREPARING, READY, EXPIRED, FAILED = "none", "preparing", "ready", "expired", "failed"


def _state(export, now) -> str:
    if export is None:
        return NONE
    if export.failed_at is not None:
        return FAILED
    if export.ready_at is None:
        return PREPARING
    return READY if is_available(export, now=now) else EXPIRED


@never_cache
@login_required
@require_http_methods(["GET", "HEAD", "POST"])
def data_export(request):
    """Show where the member's archive stands, and make one when they ask."""
    if request.method == "POST":
        return _ask(request)
    now = timezone.now()
    export = latest_export(request.user)
    again_at = next_export_at(request.user, now=now)
    context = {
        "export": export,
        "state": _state(export, now),
        "expires_at": expires_at(export) if export else None,
        "again_at": again_at,
        "kept_days": EXPORT_KEPT_FOR.days,
    }
    return render(request, "users/data_export.html", context)


def _ask(request):
    export = ask_for_export(request.user)
    if export is None:
        when = next_export_at(request.user)
        messages.info(
            request,
            _("You asked for an archive already today. You can ask again after %(when)s.")
            % {"when": date_format(timezone.localtime(when), "DATETIME_FORMAT")},
        )
        return redirect("data_export")
    try:
        build_data_export.delay(export.pk)
    except Exception as err:  # a broker that is down: say so now, not after a day of waiting
        fail(export)
        log_evt("data_export.not_queued", level="WARNING", error=type(err).__name__)
        messages.error(request, _("The archive could not be started. Try again in a few minutes."))
        return redirect("data_export")
    messages.success(
        request, _("Your archive is being prepared. You will be told here when it is ready.")
    )
    return redirect("data_export")


@login_required
def data_export_download(request, pk):
    """Hand the member their archive: theirs alone, while it is ready and has not run out."""
    export = request.user.data_exports.filter(pk=pk).first()
    if export is None or not is_available(export):
        raise Http404
    try:
        handle = export.path.open("rb")
    except OSError as err:
        raise Http404 from err
    day = timezone.localtime(export.ready_at).date().isoformat()
    response = FileResponse(
        handle,
        as_attachment=True,
        filename=f"moviebuff-{request.user.get_username()}-{day}.zip",
        content_type="application/zip",
    )
    response["Cache-Control"] = "private, no-store"
    return response
