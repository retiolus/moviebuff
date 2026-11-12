"""A peer's list, read on a page of this server's own like a shelf."""

from django.conf import settings
from django.http import Http404, HttpRequest, HttpResponse
from django.shortcuts import get_object_or_404, redirect
from django.urls import reverse

from fedi.audience import PUBLIC_AUDIENCE
from fedi.services.domains import is_suspended
from fedi.swr import schedule_list_checks
from moviebuff.pagination import page_of, paged_render
from moviebuff.shelves import LIST_ROWS_PER_PAGE, REMOTE_LIST, read_shelf
from moviebuff.throttle import may_reach_out

from .list_cards import carrier_post, may_read_list, remote_list_cards, what_was_read
from .models import FediRemoteList
from .spoilers import folded_marks


def remote_list(
    request: HttpRequest, actor_host: str, username: str, remote_list_id: int
) -> HttpResponse:
    """Render a peer's list, read with the controls a shelf is read by.

    Drawn from what this server holds and nothing else: reading it fetches
    nothing, since the titles are read by a worker
    (:mod:`fedi.services.remote_list_reading`), and one whose author nobody
    here follows is asked after by a worker too (:func:`schedule_list_checks`).
    A list kept from its reader
    answers as one that does not exist, before an address naming the wrong
    account is set right, so that the redirect says nothing either.
    """
    if not settings.ACTIVITYPUB_ENABLED or is_suspended(f"https://{actor_host}/"):
        raise Http404
    row = get_object_or_404(
        FediRemoteList.objects.select_related("remote_actor"), pk=remote_list_id
    )
    if is_suspended(row.remote_actor_id):
        raise Http404
    if not may_read_list(row, request.user):
        raise Http404
    peer = row.remote_actor
    if actor_host.lower() != peer.host.lower() or username.lower() != peer.username.lower():
        return redirect(row.get_absolute_url())
    if may_reach_out(request):
        schedule_list_checks([row])
    carrier = carrier_post(row, request.user)

    cards, shelf = read_shelf(request, REMOTE_LIST, remote_list_cards(row, request.user))
    page_obj, next_page_url = page_of(request, cards, LIST_ROWS_PER_PAGE)
    response = paged_render(
        request,
        "fedi/remote_list.html",
        "fedi/components/remote_list_entry_rows.html",
        {
            "remote_list": row,
            "peer": peer,
            "account": f"{peer.username}@{peer.host}",
            "profile_url": reverse("remote_profile", args=[peer.host, peer.username]),
            "description": folded_marks(row.description),
            "read": what_was_read(row),
            "post_url": reverse("remote_note", args=[carrier]) if carrier else "",
            "shelf": shelf,
            "page_obj": page_obj,
            "next_page_url": next_page_url,
        },
    )
    # As a peer's post is: kept off the timelines by its author is kept out of
    # search engines too.
    if row.visibility != PUBLIC_AUDIENCE:
        response["X-Robots-Tag"] = "noindex"
    return response
