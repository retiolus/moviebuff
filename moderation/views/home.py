"""The way into the moderation area, and what is waiting there."""

from django.core.exceptions import PermissionDenied
from django.http import Http404
from django.shortcuts import redirect, render

from ..access import can, capabilities_of
from ..models import Capability
from ..sections import first_section_url, sections_for
from ..selectors import instance_info, waiting_for, what_is_missing


def moderation_home(request):
    """Show what is waiting, or send whoever may not see it to the first tab they may open.

    The address of the area is the one a member of the staff is given, so it
    takes them somewhere whatever their role lets them do.
    """
    if not capabilities_of(request.user):
        raise Http404
    if not can(request.user, Capability.VIEW_DASHBOARD):
        landing = first_section_url(request.user)
        if not landing:
            raise PermissionDenied
        return redirect(landing)
    return render(
        request,
        "moderation/home.html",
        {
            "sections": sections_for(request.user, "home"),
            "waiting": waiting_for(request.user),
            "missing": what_is_missing(instance_info())
            if can(request.user, Capability.MANAGE_RULES)
            else [],
            "admin_site": request.user.is_staff,
        },
    )
