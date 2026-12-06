"""A visitor's way to their recap before signing up: pick a service, bring its history, read it.

A service's page is the members' own (:func:`moviebuff.bring_from.render_page`), for a visitor.
"""

from django.contrib import messages
from django.http import Http404, HttpResponse
from django.shortcuts import redirect, render
from django.urls import reverse
from django.utils import timezone
from django.utils.translation import get_language
from django.utils.translation import gettext as _
from django.views.decorators.cache import cache_control, never_cache
from django.views.decorators.http import require_POST

from fedi.utils import absolute_url
from imports import services as imports
from imports.models import ImportJob
from imports.selectors import tiles
from moviebuff.bring_from import render_page, visitor_page_url
from moviebuff.time_zones import counting_days_for
from moviebuff.year_page import year_page
from users.guests import door_open
from users.invitations import remember_via
from users.selectors_sign_ups import guest_in, guest_waits

from . import guests
from .door_card import KEPT_FOR, door_card


def _open_door():
    if not door_open():
        raise Http404


def _member_year(request):
    """Where a signed-in member's own year is."""
    return f"{reverse('actor', args=[request.user.username])}?tab=year"


def _page(request, guest, key):
    request.guest = guest
    return render_page(request, key)


@never_cache
def door(request):
    """Where a visitor picks the service their history comes from, then brings it."""
    _open_door()
    if request.user.is_authenticated:
        return redirect(_member_year(request))
    remember_via(request)
    guest = guest_in(request)
    if guest is not None and guest.import_jobs.exists():
        return redirect("guest_recap_yours")
    key = request.GET.get("service", "")
    if key:
        return _page(request, guest, key)
    return render(
        request,
        "recap/guest_door.html",
        {
            "tiles": tiles(None, href=visitor_page_url),
            "keeps_time_zone": True,
            "recap_year": guests.offered_year(timezone.localdate()),
            "canonical": absolute_url(reverse("guest_recap")),
            "card_url": absolute_url(reverse("guest_recap_card")),
        },
    )


@cache_control(public=True, max_age=KEPT_FOR)
def card(request):
    """The picture a link to the door shows."""
    _open_door()
    logos = [tile.logo for tile in tiles(None) if tile.logo]
    year = guests.offered_year(timezone.localdate())
    return HttpResponse(door_card(year, logos, get_language()), content_type="image/png")


@never_cache
def yours(request):
    """A visitor's recap, or how far reading their history has got."""
    guest = guest_in(request)
    if guest is None:
        return redirect("home" if request.user.is_authenticated else "guest_recap")
    job = guest.import_jobs.order_by("-created_at", "-pk").first()
    if job is None:
        # Still on its way from their server: its page says how far.
        return redirect("guest_recap")
    context = {
        "job": job,
        "kept_until": guest.userprofile.restriction_ends_at,
        "joining": guest_waits(guest),
    }
    if job.state in (ImportJob.SCANNING, ImportJob.APPLYING):
        context["progress"] = imports.progress(job)
    elif job.state != ImportJob.FAILED:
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
    return redirect("guest_recap" if door_open() else "home")
