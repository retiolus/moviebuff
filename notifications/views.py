"""The page that says what happened to a member while they were away."""

from django.conf import settings
from django.contrib import messages
from django.contrib.auth.decorators import login_required
from django.http import Http404, HttpResponse, HttpResponseBadRequest
from django.shortcuts import redirect, render
from django.urls import reverse
from django.utils import timezone
from django.utils.translation import gettext as _
from django.views.decorators.http import require_POST

from fedi.selectors import approvals_of, follow_offer, relations_of
from moviebuff.pagination import page_of, paged_render, wants_page_fragment
from users.models import UserProfile

from .forms import DeviceForm, ForgetDeviceForm
from .presence import left_view, page_named, seen_in_view
from .push import where_it_leads
from .selectors import (
    KINDS_BY_FILTER,
    filter_named,
    filters_for,
    group_stream,
    lines_for,
    newest_worth_a_sound,
    seen_at,
    unread_count,
)
from .services import linkable, notification_opened

# One line per pile, so a screenful covers far more than a feed's.
PAGE_SIZE = 30


def _mark_as_read(request, when):
    """Move the read marker to now, and say so on the instance already loaded.

    ``update()``, not a profile save, which would announce a change to every follower.
    """
    UserProfile.objects.filter(user=request.user).update(notifications_seen_at=when)
    profile = getattr(request.user, "userprofile", None)
    if profile is not None:
        profile.notifications_seen_at = when


def _offer_to_follow_back(request, lines) -> None:
    """Hang a follow button on every line that is about one person following.

    Only where the pile holds one: a button under three names would belong to the last.
    """
    offered = [
        line
        for line in lines
        if line["total"] == 1 and line["kind"] in ("follow", "accept") and line["actor_id"]
    ]
    if not offered:
        return
    relations = relations_of(request.user, [line["actor_id"] for line in offered])
    approvals = approvals_of(line["actor_id"] for line in offered)
    here = request.get_full_path()
    for line in offered:
        line["follow"] = follow_offer(
            request.user,
            line["actor_id"],
            line["actor_handle"],
            next_url=here,
            relation=relations.get(line["actor_id"]),
            approves=approvals[line["actor_id"]],
        )


@login_required
def notifications(request):
    """Show what people did, newest pile first.

    Opening marks it read, after the lines are drawn and on the first screenful only.
    """
    chosen = filter_named(request.GET.get("kind", ""))
    marker = seen_at(request.user)
    page_obj, next_page_url = page_of(
        request, group_stream(request.user, KINDS_BY_FILTER[chosen]), PAGE_SIZE
    )
    lines = lines_for(list(page_obj), request.user, marker=marker)
    _offer_to_follow_back(request, lines)

    whole_page = not wants_page_fragment(request)
    if page_obj.number == 1 and whole_page:
        _mark_as_read(request, timezone.now())

    return paged_render(
        request,
        "notifications/page.html",
        "notifications/partials/lines.html",
        {
            "lines": lines,
            # A scroll asking for more lines draws no strip.
            "filters": filters_for(request.user, chosen) if whole_page else [],
            "chosen": chosen,
            "next_page_url": next_page_url,
        },
    )


@login_required
def open_notification(request, pk: int):
    """Go where a push is about, marking that one notification read on the way.

    A GET, because a tapped notification opens a window and can do nothing else.
    """
    row = notification_opened(user=request.user, pk=pk)
    if row is None:
        raise Http404
    return redirect(linkable(where_it_leads(row)) or reverse("notifications"))


@login_required
def notification_count(request):
    """Answer a poll with what is waiting, ready to replace what is on the page.

    A page in view asking means the member is here, so no push; a background tab asks with ``away``.
    """
    if request.GET.get("away") != "1":
        seen_in_view(request.user.pk, page_named(request.GET.get("page_id")))
    return render(
        request,
        "notifications/partials/counts.html",
        {
            "count": (waiting := unread_count(request.user)),
            "label": "99+" if waiting > 99 else str(waiting),
            "on_list": request.GET.get("on") == "list",
            # Resolved, never echoed: it ends up in an address.
            "kind": filter_named(request.GET.get("kind", "")),
            "ring": newest_worth_a_sound(request.user),
        },
    )


@require_POST
@login_required
def notification_page_left(request):
    """Hear that a page went out of view, so a push is not held for it."""
    left_view(request.user.pk, page_named(request.POST.get("page_id")))
    return HttpResponse(status=204)


# --- Devices -----------------------------------------------------------------


def _panel():
    """Come back to the panel that was pressed, rather than to the first tab."""
    return redirect(f"{reverse('settings')}?tab=notifications")


@login_required
@require_POST
def remember_device(request):
    """Take down where to reach this browser when MovieBuff is closed.

    Called again when the address changed or a day went by: heals a silently replaced subscription.
    """
    if not settings.WEBPUSH_ENABLED:
        # Nothing was minted, so there is nothing to subscribe to; not the caller's error, no retry.
        return HttpResponse(status=503)
    form = DeviceForm(request.POST)
    if not form.is_valid():
        return HttpResponseBadRequest()
    form.remember(request.user, described_as=request.headers.get("User-Agent", ""))
    return HttpResponse(status=204)


@login_required
@require_POST
def forget_device(request):
    """Stop telling one browser. Answers a script or a person, whichever asked."""
    form = ForgetDeviceForm(request.POST)
    scripted = request.headers.get("X-Requested-With") == "script"
    if not form.is_valid():
        if scripted:
            return HttpResponseBadRequest()
        messages.error(request, _("That device is not one of yours."))
        return _panel()

    removed = form.forget(request.user)
    if scripted:
        return HttpResponse(status=204)
    if removed:
        messages.success(request, _("That device will not be notified again."))
    return _panel()
