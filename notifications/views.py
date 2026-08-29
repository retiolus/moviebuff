"""The page that says what happened to a member while they were away."""

from django.contrib.auth.decorators import login_required
from django.shortcuts import render
from django.utils import timezone

from moviebuff.pagination import page_of, paged_render, wants_page_fragment
from users.models import UserProfile

from .selectors import (
    FILTERS,
    KINDS_BY_FILTER,
    filter_named,
    group_stream,
    lines_for,
    seen_at,
    unread_count,
)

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

    if page_obj.number == 1 and not wants_page_fragment(request):
        _mark_as_read(request, timezone.now())

    return paged_render(
        request,
        "notifications/page.html",
        "notifications/partials/lines.html",
        {
            "lines": lines,
            "filters": FILTERS,
            "chosen": chosen,
            "next_page_url": next_page_url,
        },
    )


@login_required
def count(request):
    """Answer a poll with what is waiting, ready to replace what is on the page.

    Every piece of the answer names the element it replaces rather than being
    swapped in where the poll sits: the two bars are in different corners, and
    only one of them is on screen at a time.

    ``on=list`` is the notifications page asking for one thing more — whether
    anything has arrived under the reader since they opened it. The filter comes
    with it so that the offer to show it leads back to the list being read, and
    it is resolved through ``filter_named`` rather than trusted, because it ends
    up in an address.
    """
    return render(
        request,
        "notifications/partials/counts.html",
        {
            "count": (waiting := unread_count(request.user)),
            "label": "99+" if waiting > 99 else str(waiting),
            "on_list": request.GET.get("on") == "list",
            "kind": filter_named(request.GET.get("kind", "")),
        },
    )
