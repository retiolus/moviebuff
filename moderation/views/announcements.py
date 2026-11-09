"""Announcements: what the staff shows at the top of every page, and for how long."""

from django.contrib import messages
from django.shortcuts import get_object_or_404, redirect, render
from django.utils import timezone
from django.utils.translation import gettext as _
from django.views.decorators.http import require_POST

from moviebuff.pagination import page_of, paged_render

from ..access import staff_required
from ..forms import AnnouncementForm
from ..models import Announcement, Capability
from ..sections import sections_for
from ..services.instance import announcement_end, announcement_publish, announcement_update

PER_PAGE = 30


@staff_required(Capability.MANAGE_ANNOUNCEMENTS)
def moderation_announcements(request):
    form = AnnouncementForm(request.POST or None, initial={"starts_at": timezone.localtime()})
    if request.method == "POST" and form.is_valid():
        announcement_publish(by=request.user, **form.cleaned_data)
        messages.success(request, _("Announcement published."))
        return redirect("moderation_announcements")
    page, next_page_url = page_of(
        request, Announcement.objects.select_related("created_by"), PER_PAGE
    )
    response = paged_render(
        request,
        "moderation/announcements.html",
        "moderation/partials/announcement_rows.html",
        {
            "sections": sections_for(request.user, "announcements"),
            "form": form,
            "announcements": page.object_list,
            "next_page_url": next_page_url,
            "now": timezone.now(),
        },
    )
    if form.errors:
        response.status_code = 400
    return response


@staff_required(Capability.MANAGE_ANNOUNCEMENTS)
def moderation_announcement(request, announcement_id):
    announcement = get_object_or_404(Announcement, pk=announcement_id)
    initial = {
        "text": announcement.text,
        "starts_at": timezone.localtime(announcement.starts_at),
        "ends_at": timezone.localtime(announcement.ends_at) if announcement.ends_at else None,
    }
    form = AnnouncementForm(request.POST or None, initial=initial)
    if request.method == "POST" and form.is_valid():
        announcement_update(by=request.user, announcement=announcement, **form.cleaned_data)
        messages.success(request, _("Announcement saved."))
        return redirect("moderation_announcements")
    return render(
        request,
        "moderation/announcement_form.html",
        {"announcement": announcement, "form": form},
        status=400 if form.errors else 200,
    )


@staff_required(Capability.MANAGE_ANNOUNCEMENTS)
@require_POST
def moderation_announcement_end(request, announcement_id):
    announcement = get_object_or_404(Announcement, pk=announcement_id)
    if announcement_end(by=request.user, announcement=announcement):
        messages.success(request, _("Announcement ended."))
    return redirect("moderation_announcements")
