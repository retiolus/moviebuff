"""One long list read a screenful at a time: the slice asked for, and the address continuing it."""

from __future__ import annotations

from django.core.paginator import Page, Paginator
from django.shortcuts import render
from django.utils.cache import patch_vary_headers

# Reviews per screenful: fewer than a poster grid, a review is as tall as somebody had to say.
REVIEWS_PER_PAGE = 10

# Rows a merged feed reaches back, as far as Mastodon keeps a home feed; a page past it is the last.
FEED_DEPTH = 800


def opening_slice(object_list, per_page, url):
    """Return a list's first screenful, and the address of the page holding the rest.

    For a list inside a bigger page: the continuation is a page of its own, not a bare fragment.
    """
    page = Paginator(object_list, per_page).get_page(1)
    return list(page), f"{url}?page=2" if page.has_next() else ""


def page_of(request, object_list, per_page, *, param="page", also=None) -> tuple[Page, str]:
    """Return the slice that was asked for, and the URL that continues it, keeping the address.

    ``also`` sets more of the continuation's query, such as which of several lists it continues.
    """
    page = Paginator(object_list, per_page).get_page(request.GET.get(param))
    if not page.has_next():
        return page, ""
    return page, continuation(request, page.next_page_number(), param=param, also=also)


def continuation(request, number, *, param="page", also=None) -> str:
    query = request.GET.copy()
    query[param] = number
    for key, value in (also or {}).items():
        query[key] = value
    return f"{request.path}?{query.urlencode()}"


def page_number(request, param: str = "page") -> int:
    try:
        asked = int(request.GET.get(param, 1))
    except (TypeError, ValueError):
        return 1
    return asked if asked > 0 else 1


def page_window(request, per_page, *, param="page") -> int:
    """How far into a stream the page being asked for reaches, never past ``FEED_DEPTH``."""
    return min(per_page * page_number(request, param) + 1, FEED_DEPTH)


def merge_newest_first(streams, request, per_page, *, key, param="page") -> list:
    """Interleave several ordered streams, reading only as far as the page asked.

    Each stream is sorted, so ``page x per_page`` rows of each suffice, plus one for "more".
    """
    window = page_window(request, per_page, param=param)
    rows = [row for stream in streams for row in stream[:window]]
    rows.sort(key=lambda row: row[key], reverse=True)
    return rows[:window]


def wants_page_fragment(request) -> bool:
    return request.headers.get("HX-Request") == "true"


def paged_render(request, template, fragment, context):
    """Render the page, or only the slice a scroll asked for; the answer varies on who asks."""
    target = fragment if wants_page_fragment(request) else template
    response = render(request, target, context)
    patch_vary_headers(response, ["HX-Request"])
    return response
