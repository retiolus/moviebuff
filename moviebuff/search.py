"""The one search that spans the whole catalogue: movies and shows together.

A single field at the top of every page reaches here. It asks TMDB's
``/search/multi`` endpoint, so a title the reader half-remembers turns up
whether it was a film or a series, in a single list ranked the same way for
both — read as far as the reader scrolls, and kept a while for whoever asks the
same thing next (:mod:`moviebuff.catalogue_search`). A query that begins with
``@`` is about people, not the catalogue, and is handed to the account search
instead. A ``#word`` opens what is filed under that word. A query that is a web
address is about whatever stands at it — a post, a film, a series — and opens
that. Those three are the only things this view forwards on.

The view stays thin: it resolves the words, asks the connector, normalises each
hit into the one shape the row template reads, and renders. The movies app fills
in a movie's directors and other titles; a show carries neither.
"""

import requests
from django.contrib import messages
from django.shortcuts import redirect, render
from django.utils.translation import get_language
from django.utils.translation import gettext as _

from fedi.hashtags import hashtag_key
from fedi.services.links import page_for_address
from moviebuff import catalogue_search
from moviebuff.pagination import (
    continuation,
    page_number,
    page_of,
    paged_render,
    wants_page_fragment,
)
from moviebuff.shelves import marks_on
from moviebuff.throttle import client_address, within_budget
from movies.models import Movie
from movies.services import attach_extras
from movies.utils import tmdb_poster_url
from tv.models import TvShow
from users.selectors import accounts_named

# A screenful of results.
RESULTS_PER_PAGE = 10

# The reader may narrow a search to one kind. Unset means both, which is the
# default: a title is looked for wherever it might be before it is looked for in
# one place. A narrowed search asks TMDB the kind's own endpoint, which returns a
# fuller list of that one kind than the blended one does.
_FILTERS = ("movie", "tv")

# How many searches one client may put to TMDB in a minute. A search for words
# nobody here has looked for before costs a call for the list and one more for
# each movie on the page shown, so a client sweeping words at random spends
# something like ten times what it looks like — against a key both servers
# share, and whose limit neither of them sets.
SEARCH_RATELIMIT = 20


def may_search(ip):
    """Whether this client may put another search to TMDB this minute.

    The window, and the rule that a request carrying no address is let through
    rather than refused, are :func:`moviebuff.throttle.within_budget`'s and are
    stated once there. What is left here is what a search is counted per and how
    many of them a client gets.
    """
    return within_budget("search:tmdb", ip, SEARCH_RATELIMIT)


def out_of_budget(request):
    """Spend one of this client's questions to TMDB, or the page refusing it.

    The search field is not the only address that puts a number to TMDB on a
    client's say-so: the two that turn a TMDB id into a page here do the same,
    off an id the client chose, so they are counted against this budget rather
    than one of their own. Sharing the key is the point — a second counter would
    only hand a sweep a second allowance to spend on the same key.

    What answers a refusal is the search page, not a bare status: on the other
    end is a reader who followed a link, and what they are owed is somewhere to
    go next. Returns ``None`` when there is room left, so a caller reads
    ``if response := out_of_budget(request)``.
    """
    if may_search(client_address(request)):
        return None
    messages.error(request, _("Too many searches at once. Wait a minute and try again."))
    return render(
        request,
        "moviebuff/search_results.html",
        {"query": "", "active_type": "all"},
        status=429,
    )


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
    if query.startswith("#"):
        # A hashtag is a word posts are filed under, not a title: it opens the
        # page of what is filed there, the one every hashtag we publish links to.
        key = hashtag_key(query)
        if key and not any(ch.isspace() for ch in key):
            return redirect("tag_timeline", name=key)
    kind = request.GET.get("type")
    if kind not in _FILTERS:
        kind = None
    if not query:
        return render(
            request, "moviebuff/search_results.html", {"query": "", "active_type": kind or "all"}
        )
    # An address is not a title. Somebody who pastes one is holding something and
    # asking to read it here, and asking TMDB about it would only spend a request
    # to answer that no film is called that.
    #
    # A link pasted whole says outright that it is one, and is answered as one
    # even when nothing here matches it. A few words that merely look like an
    # address — a title with a dot in it — are checked against what this server
    # already holds and then searched for as the title they probably are, so
    # that reading a query generously can gain a reader a post but never cost
    # them a search.
    pasted_a_link = query.lower().startswith(("http://", "https://"))
    page = page_for_address(
        query,
        client_ip=client_address(request),
        allow_fetch=pasted_a_link,
    )
    if page:
        return redirect(page)
    if pasted_a_link:
        return render(
            request,
            "moviebuff/search_results.html",
            {"query": query, "active_type": kind or "all", "asked_for_a_link": True},
        )

    found = _find(request, query, kind)
    hits = catalogue_search.rank(found.hits, query, held=_held(found.hits))
    results = [_card(hit) for hit in hits]
    page_obj, next_page_url = page_of(request, results, RESULTS_PER_PAGE)
    if not next_page_url and found.more and page_obj.number * RESULTS_PER_PAGE == len(results):
        # The screenful ends where what has been read ends, and TMDB has more:
        # the next one is read when it is asked for, not now to prove it exists.
        next_page_url = continuation(request, page_obj.number + 1)
    # Directors and other titles cost a call per movie, so they are fetched only
    # for the movies on the ten results about to be shown — never for a page
    # nobody has scrolled to, and never for a show, which has neither to give.
    _attach_movie_extras(page_obj.object_list)
    # Where the reader already has each one, so a title they logged last year
    # does not read as a stranger in the list.
    marks = marks_on(request.user, page_obj.object_list)
    for card in page_obj.object_list:
        card["marks"] = marks.get((card["kind"], card["tmdb_id"]), set())
    return paged_render(
        request,
        "moviebuff/search_results.html",
        "moviebuff/components/search_result_rows.html",
        {
            "page_obj": page_obj,
            "next_page_url": next_page_url,
            "query": query,
            "active_type": kind or "all",
            # Exact once everything within reach has been read; until then, only
            # what has been — never a figure TMDB counts people into.
            "result_count": len(results),
            "result_count_is_exact": not found.more,
            "accounts": _accounts(request, query, kind, page_obj.number),
        },
    )


def _accounts(request, query, kind, number) -> list:
    """Name the accounts the words also match, above the first screenful.

    Somebody looking for a friend by name typed it without the @ and was shown
    films. Only on the first page of an unnarrowed search: a reader who asked
    for films, or who is scrolling, has already said what they are after.
    """
    if kind or number != 1 or wants_page_fragment(request):
        return []
    return accounts_named(query)


def _find(request, query, kind) -> catalogue_search.Found:
    """Read the search as far as the screenful asked for, and say what stopped it.

    The kind's own endpoint is asked when the reader has narrowed the search,
    because it returns a fuller list of that one kind than the blended ``multi``
    does. Only a page nobody has asked for lately costs a search from this
    client's budget, and a search that reads several pages costs one.
    """
    spend = catalogue_search.budget_of(lambda: may_search(client_address(request)))
    try:
        found = catalogue_search.find(
            query,
            kind,
            wanted=page_number(request) * RESULTS_PER_PAGE,
            spend=spend,
            # TMDB answers in English unless told otherwise, so a French reader
            # was shown "Amélie" and an English summary for a film they know by
            # its French title. It searches every translation either way; this
            # only says which one to show.
            language=get_language(),
        )
    except (requests.RequestException, ValueError):
        messages.error(request, _("Search is unavailable right now. Please try again."))
        return catalogue_search.Found()
    if found.cut_short:
        messages.error(request, _("Too many searches at once. Wait a minute and try again."))
    return found


def _held(hits) -> set[tuple[str, int]]:
    """Say which of the hits this server already holds, as ``(kind, tmdb_id)`` pairs."""
    window = hits[: catalogue_search.RANKED_WINDOW]
    ids = {
        kind: [h["id"] for h in window if h.get("media_type") == kind] for kind in ("movie", "tv")
    }
    held = {
        ("movie", i)
        for i in Movie.objects.filter(tmdb_id__in=ids["movie"]).values_list("tmdb_id", flat=True)
    }
    held |= {
        ("tv", i)
        for i in TvShow.objects.filter(tmdb_id__in=ids["tv"]).values_list("tmdb_id", flat=True)
    }
    return held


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
