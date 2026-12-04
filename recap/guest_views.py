"""A visitor's way to their recap before signing up: pick a service, send its export, read it."""

from django.contrib import messages
from django.http import Http404
from django.shortcuts import redirect, render
from django.urls import reverse
from django.utils import timezone
from django.utils.translation import get_language
from django.utils.translation import gettext as _
from django.views.decorators.cache import never_cache
from django.views.decorators.http import require_POST

from imports import services as imports
from imports.models import ImportJob
from imports.sources import source, uploaded_sources
from moviebuff.service_tiles import Tile, logo_of
from moviebuff.time_zones import counting_days_for
from moviebuff.year_page import year_page
from users.selectors_sign_ups import guest_in, guest_waits

from . import guests
from .forms import GuestUploadForm

KEEP_TEMPLATE = "recap/components/keep.html"


def _open_door():
    if not guests.door_open():
        raise Http404


def _member_year(request):
    """Where a signed-in member's own year is."""
    return f"{reverse('actor', args=[request.user.username])}?tab=year"


def _tiles() -> list[Tile]:
    door = reverse("guest_recap")
    found = {}
    for each in uploaded_sources():
        key = each.service_key
        found.setdefault(key, Tile(key=key, name=str(each.label), href=f"{door}?service={key}"))
    return list(found.values())


def _roads(key: str, refused=None) -> list[dict]:
    """The files ``key`` is imported from, each with its form: one that came back refused kept."""
    roads = []
    for each in uploaded_sources():
        if each.service_key != key:
            continue
        form = refused if refused is not None and refused["source"].value() == each.key else None
        roads.append(
            {
                "template": each.road_template,
                "source": each,
                "form": form
                or GuestUploadForm(initial={"source": each.key}, auto_id=f"id_{each.key}_%s"),
                "action": reverse("guest_recap_send"),
                "keep": KEEP_TEMPLATE,
            }
        )
    return roads


def _door(request, key: str = "", refused=None, status=200):
    roads = _roads(key, refused) if key else []
    return render(
        request,
        "recap/guest_door.html",
        {
            "tiles": _tiles(),
            "roads": roads,
            "service": key if roads else "",
            "service_name": roads[0]["source"].label if roads else "",
            "logo": logo_of(key) if roads else "",
        },
        status=status,
    )


@never_cache
def door(request):
    """Where a visitor picks the service their history comes from."""
    _open_door()
    if request.user.is_authenticated:
        return redirect(_member_year(request))
    if guest_in(request) is not None:
        return redirect("guest_recap_yours")
    return _door(request, request.GET.get("service", ""))


@require_POST
def send(request):
    """Read a visitor's export into a guest account, once they agreed it is kept."""
    _open_door()
    if request.user.is_authenticated:
        return redirect(_member_year(request))
    if guest_in(request) is not None:
        return redirect("guest_recap_yours")
    form = GuestUploadForm(request.POST, request.FILES)
    found = source(form["source"].value() or "")
    if found is None or not found.uploaded:
        return redirect("guest_recap")
    if not form.is_valid():
        return _door(request, found.service_key, refused=form, status=400)
    if refused := guests.refusal(request):
        messages.error(request, refused)
        return _door(request, found.service_key, refused=form, status=429)
    try:
        guests.start(
            request,
            form.cleaned_data["source"],
            form.cleaned_data["upload"],
            filename=form.cleaned_data["filename"],
            language=get_language(),
        )
    except imports.UnreadableExport as error:
        form.add_error("export", str(error))
        return _door(request, found.service_key, refused=form, status=400)
    return redirect("guest_recap_yours")


@never_cache
def yours(request):
    """A visitor's recap, or how far reading their history has got."""
    guest = guest_in(request)
    if guest is None:
        return redirect("home" if request.user.is_authenticated else "guest_recap")
    job = guest.import_jobs.order_by("-created_at", "-pk").first()
    context = {
        "job": job,
        "kept_until": guest.userprofile.restriction_ends_at,
        "joining": guest_waits(guest),
    }
    if job is not None and job.state in (ImportJob.SCANNING, ImportJob.APPLYING):
        context["progress"] = imports.progress(job)
    elif job is not None and job.state != ImportJob.FAILED:
        with counting_days_for(guest):
            year = year_page(guest, request, timezone.localdate())
        # Shelves are a member's: a guest's blocks lead nowhere.
        year.pop("shelf")
        context["year"] = year
    return render(request, "recap/guest.html", context)


@require_POST
def erase(request):
    """Erase a visitor's guest account now, at their word."""
    guest = guest_in(request)
    if guest is not None:
        guests.erase(request, guest)
        messages.success(request, _("Your history is erased."))
    return redirect("guest_recap" if guests.door_open() else "home")
