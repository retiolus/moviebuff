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

# One line per pile, so a screenful here covers far more than a screenful of a
# feed does.
PAGE_SIZE = 30


def _mark_as_read(request, when):
    """Move the read marker to now, and say so on the instance already loaded.

    Written with ``update()`` and not by saving the profile: saving one
    announces a profile change to every follower this member has (see
    ``users.models.announce_profile_change``), and opening a page is not a
    change of profile. The instance is corrected by hand afterwards because the
    bar at the top of *this* page is drawn from it, and would otherwise still
    be counting what the reader is looking at.
    """
    UserProfile.objects.filter(user=request.user).update(notifications_seen_at=when)
    profile = getattr(request.user, "userprofile", None)
    if profile is not None:
        profile.notifications_seen_at = when


def _offer_to_follow_back(request, lines) -> None:
    """Hang a follow button on every line that is about one person following.

    Only where the pile holds one of them. Twelve hours of follows are one line
    with three faces on it, and a button under a line naming three people would
    be a button for whichever of them arrived last — which is not a thing a
    reader can be asked to work out. Their names are links; the profile is
    where a pile of them is answered.

    The relationships are read for the page at once, so a screenful of new
    followers costs one query rather than one apiece.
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

    Opening the page is what marks it read — that is what a reader means by
    opening it — and the marker moves only once the lines have been drawn
    against its old value, so what is new is still shown as new this once.
    Only the first screenful moves it: scrolling further back is reading older
    things, not newer ones.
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

    A GET, because a tapped notification opens a window and can do nothing
    else; it moves a read marker, as opening the list does.
    """
    row = notification_opened(user=request.user, pk=pk)
    if row is None:
        raise Http404
    return redirect(linkable(where_it_leads(row)) or reverse("notifications"))


@login_required
def notification_count(request):
    """Answer a poll with what is waiting, ready to replace what is on the page.

    Every piece of the answer names the element it replaces rather than being
    swapped in where the poll sits: the two bars are in different corners, and
    only one of them is on screen at a time.

    ``on=list`` is the notifications page asking for one thing more — whether
    anything has arrived under the reader since they opened it. The filter comes
    with it so that the offer to show it leads back to the list being read, and
    it is resolved through ``filter_named`` rather than trusted, because it ends
    up in an address.

    A page in view asking is the member being here, and a push about what it
    brings back would be one too many. A page in a background tab asks too,
    less often and with ``away``, to know when to ring; that is not being here.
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
            "kind": filter_named(request.GET.get("kind", "")),
            "ring": newest_worth_a_sound(request.user),
        },
    )


@require_POST
@login_required
def notification_page_left(request):
    """Hear that a page went out of view, so that a push is no longer held for it."""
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

    Answers a script rather than a person, so it answers in status codes and
    says nothing a page would have to render. Called again when the browser's
    address changed or a day went by, which is what heals a subscription the browser
    has quietly replaced — nothing else would ever notice.
    """
    if not settings.WEBPUSH_ENABLED:
        # Nothing was minted, so there is nothing to subscribe to. Not an error
        # on the caller's part, and not something to retry.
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
