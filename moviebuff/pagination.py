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


def page_of(request, object_list, per_page, *, param="page") -> tuple[Page, str]:
    """Return the slice that was asked for, and the URL that continues it.

    The continuation keeps everything else the address carried — the tab being
    read, the words that were searched for — because what comes next is the
    next part of *this* list, not of the one shown by default.
    """
    page = Paginator(object_list, per_page).get_page(request.GET.get(param))
    if not page.has_next():
        return page, ""
    query = request.GET.copy()
    query[param] = page.next_page_number()
    return page, f"{request.path}?{query.urlencode()}"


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
