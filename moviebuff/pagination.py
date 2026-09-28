"""One long list, read a screenful at a time.

Every list on the site is served the same way: the slice that was asked for, and
the address of the one that continues it. What the browser does with that
address is its own business — follow it as a link, or fetch it when the bottom
of the list comes into view — because both are the same request, and the server
answers it with the same rows.
"""

from __future__ import annotations

from django.core.paginator import Page, Paginator
from django.shortcuts import render
from django.utils.cache import patch_vary_headers

# How many reviews a screenful is, wherever reviews are listed. Fewer than a
# grid of posters holds, because a review is as tall as somebody had to say.
REVIEWS_PER_PAGE = 10


def opening_slice(object_list, per_page, url):
    """Return a list's first screenful, and the address of the page holding the rest.

    For a list that lives inside a bigger page rather than being one. What
    continues it is not another slice of the same address — that would redraw
    everything around it on every screenful, and would leave a reader without
    script looking at a fragment with no page around it — but a page of its own,
    which is also an address the whole list can be sent at.
    """
    page = Paginator(object_list, per_page).get_page(1)
    return list(page), f"{url}?page=2" if page.has_next() else ""


def page_of(request, object_list, per_page, *, param="page") -> tuple[Page, str]:
    """Return the slice that was asked for, and the URL that continues it.

    The continuation keeps everything else the address carried — the tab being
    read, the words that were searched for — because what comes next is the
    next part of *this* list, not of the one shown by default.
    """
    page = Paginator(object_list, per_page).get_page(request.GET.get(param))
    if not page.has_next():
        return page, ""
    return page, continuation(request, page.next_page_number(), param=param)


def continuation(request, number, *, param="page") -> str:
    """Return this address with ``number`` as the page, everything else it carried kept."""
    query = request.GET.copy()
    query[param] = number
    return f"{request.path}?{query.urlencode()}"


def page_number(request, param: str = "page") -> int:
    """Return the page being asked for, however the address spells it."""
    try:
        asked = int(request.GET.get(param, 1))
    except (TypeError, ValueError):
        return 1
    return asked if asked > 0 else 1


def page_window(request, per_page, *, param="page") -> int:
    """How far into a stream the page being asked for reaches.

    What a caller shaping its rows in Python needs in order to read no more of
    them than the merge below is going to keep.
    """
    return per_page * page_number(request, param) + 1


def merge_newest_first(streams, request, per_page, *, key, param="page") -> list:
    """Interleave several ordered streams, reading only as far as the page asked.

    Two tables cannot be paginated by one query, so a feed drawn from both is
    merged here instead. What makes that affordable is that each stream is
    already sorted: everything on the page being asked for lies within the first
    ``page × per_page`` rows of one stream or the other, so that is all either of
    them is asked for. One row beyond is read as well — it is what tells the
    marker at the bottom of the list whether there is more to come.
    """
    window = page_window(request, per_page, param=param)
    rows = [row for stream in streams for row in stream[:window]]
    rows.sort(key=lambda row: row[key], reverse=True)
    return rows


def wants_page_fragment(request) -> bool:
    """Say whether the browser is asking for one more slice, not a whole page."""
    return request.headers.get("HX-Request") == "true"


def paged_render(request, template, fragment, context):
    """Render the page, or only the slice that a scroll asked to continue it.

    One address answers both, so anything caching it is told that the answer
    depends on who is asking.
    """
    target = fragment if wants_page_fragment(request) else template
    response = render(request, target, context)
    patch_vary_headers(response, ["HX-Request"])
    return response
