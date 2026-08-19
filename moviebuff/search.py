"""The one search that spans the whole catalogue: movies and shows together.

A single field at the top of every page reaches here. It asks TMDB once, over
the ``/search/multi`` endpoint, so a title the reader half-remembers turns up
whether it was a film or a series, in a single list ranked the same way for
both. A query that begins with ``@`` is about people, not the catalogue, and is
handed to the account search instead. A query that is a web address is about a
post, and opens it. Those two are the only things this view forwards on.

The view stays thin: it resolves the words, asks the connector, normalises each
hit into the one shape the row template reads, and renders. The movies app fills
in a movie's directors and other titles; a show carries neither.
"""

import requests
from django.conf import settings
from django.contrib import messages
from django.shortcuts import redirect, render
from django.utils.translation import gettext as _

from connectors.tmdb_connector import TMDbConnector
from fedi.selectors import post_page_for
from moviebuff.pagination import page_of, paged_render
from movies.services import attach_extras
from movies.utils import tmdb_poster_url

# TMDB tags every multi-search hit with the kind of thing it found. People are
# reached the other way — the @ prefix — so only these two are kept here.
_KEPT_KINDS = ("movie", "tv")

# The reader may narrow a search to one kind. Unset means both, which is the
# default: a title is looked for wherever it might be before it is looked for in
# one place. A narrowed search asks TMDB the kind's own endpoint, which returns a
# fuller list of that one kind than the blended one does.
_FILTERS = ("movie", "tv")


def _card(result):
    """Normalise one TMDB multi-search hit into what the row template reads.

    A movie and a show name the same things differently — ``title`` against
    ``name``, ``release_date`` against ``first_air_date`` — so the difference is
    settled here, once, and everything downstream reads a single shape.
    """
    kind = result.get("media_type")
    if kind == "tv":
        title = result.get("name", "")
        original = result.get("original_name", "")
        date = result.get("first_air_date", "")
    else:
        title = result.get("title", "")
        original = result.get("original_title", "")
        date = result.get("release_date", "")
    return {
        "kind": kind,
        "tmdb_id": result.get("id"),
        "title": title,
        "original_title": original,
        "year": (date or "")[:4],
        "overview": result.get("overview", ""),
        "poster_url_thumb": tmdb_poster_url(result.get("poster_path"), size="w185"),
        # Filled in for the movies on the shown page only; a show has neither.
        "directors": [],
        "alternative_titles": [],
    }


def search(request):
    # The field at the top of every page submits here, and so does the form on
    # this page when it is opened with nothing asked for yet. An address with no
    # words in it is a page inviting a search, not a search that found nothing.
    query = (request.GET.get("q") or "").strip()
    if query.startswith("@"):
        from users.views import search_profiles

        # The words, not the request: both halves of one address have to be
        # looking at the same query, or a handle pasted with a space in front of
        # it is read as a handle here and as something else over there.
        return search_profiles(request, query)
    kind = request.GET.get("type")
    if kind not in _FILTERS:
        kind = None
    if not query:
        return render(
            request, "moviebuff/search_results.html", {"query": "", "active_type": kind or "all"}
        )
    if query.lower().startswith(("http://", "https://")):
        # An address is not a title. Somebody who pastes one is holding a post
        # and asking to read it here, and asking TMDB about it would only spend
        # a request to answer that no film is called that.
        page = post_page_for(query)
        if page:
            return redirect(page)
        return render(
            request,
            "moviebuff/search_results.html",
            {"query": query, "active_type": kind or "all", "asked_for_a_post": True},
        )

    results = []
    try:
        raw = _fetch(query, kind)
    except (requests.RequestException, ValueError):
        messages.error(request, _("Search is unavailable right now. Please try again."))
    else:
        results = [_card(r) for r in raw if r.get("media_type") in _KEPT_KINDS]

    page_obj, next_page_url = page_of(request, results, 10)
    # Directors and other titles cost a call per movie, so they are fetched only
    # for the movies on the ten results about to be shown — never for a page
    # nobody has scrolled to, and never for a show, which has neither to give.
    _attach_movie_extras(page_obj.object_list)
    return paged_render(
        request,
        "moviebuff/search_results.html",
        "moviebuff/components/search_result_rows.html",
        {
            "page_obj": page_obj,
            "next_page_url": next_page_url,
            "query": query,
            "active_type": kind or "all",
        },
    )


def _fetch(query, kind):
    """Ask TMDB for ``query``, blended across kinds or narrowed to one of them.

    The kind's own endpoint is asked when the reader has narrowed the search,
    because it returns a fuller list of that one kind than the blended
    ``multi`` does; each hit is tagged with the kind it came from so the rest of
    the view reads the two paths the same way.
    """
    connector = TMDbConnector(api_key=settings.TMDB_API_KEY)
    if kind == "movie":
        raw = connector.search_movie(query)
    elif kind == "tv":
        raw = connector.search_tv(query)
    else:
        return connector.search_multi(query)
    for result in raw:
        result["media_type"] = kind
    return raw


def _attach_movie_extras(cards):
    """Give the movie cards on a page their directors and other titles, in place."""
    movies = [card for card in cards if card["kind"] == "movie"]
    if not movies:
        return
    # attach_extras keys on ``id`` and writes ``directors`` and
    # ``alternative_titles`` back onto each dict it is handed, so it is fed a
    # proxy per movie and the answers are copied onto the cards themselves.
    proxies = [{"id": card["tmdb_id"]} for card in movies]
    attach_extras(proxies)
    for card, extra in zip(movies, proxies, strict=True):
        card["directors"] = extra["directors"]
        card["alternative_titles"] = extra["alternative_titles"]
