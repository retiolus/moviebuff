"""The one search spanning movies and shows; ``@``, ``#`` and pasted addresses are forwarded on."""

from urllib.parse import urlencode

import requests
from django.contrib import messages
from django.shortcuts import redirect, render
from django.urls import reverse
from django.utils.cache import patch_vary_headers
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
from moviebuff.sensitive import Category
from moviebuff.sensitive_titles import hidden_categories, hit_categories, warned_hits
from moviebuff.shelves import shelves_on
from moviebuff.throttle import client_address, log_in_first, may_reach_out, within_budget
from movies.models import Movie
from movies.services import attach_extras
from movies.utils import tmdb_poster_url
from people.crafts import department_label
from tv.models import TvShow
from users.selectors import accounts_named

RESULTS_PER_PAGE = 10

# Unset means both kinds; a narrowed search asks TMDB's own endpoint, which returns a fuller list.
_FILTERS = ("movie", "tv", catalogue_search.PEOPLE)

# People named above the titles of an unnarrowed search, and in its suggestions.
PEOPLE_SHOWN = 3
PEOPLE_SUGGESTED = 2

KNOWN_FOR = 3

# Searches per client per minute: an unseen query costs a call plus one per movie shown, on a key
# both servers share.
SEARCH_RATELIMIT = 20


def may_search(ip):
    """Whether this client may put another search to TMDB this minute."""
    return within_budget("search:tmdb", ip, SEARCH_RATELIMIT)


def out_of_budget(request):
    """Spend one of this client's questions to TMDB, or return the search page refusing it.

    The views that turn a TMDB id into a page spend this same budget: a second would double a sweep.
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
    """Normalise one TMDB search hit into what the row template reads."""
    kind = result.get("media_type")
    if kind == catalogue_search.PEOPLE:
        return _person_card(result)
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
        "directors": [],
        "alternative_titles": [],
        "categories": hit_categories(result),
    }


def _person_card(result):
    """Normalise one TMDB person into the row a search draws for them."""
    known_for = [
        work.get("title") or work.get("name")
        for work in result.get("known_for") or []
        if isinstance(work, dict) and (work.get("title") or work.get("name"))
    ]
    return {
        "kind": catalogue_search.PEOPLE,
        "tmdb_id": result.get("id"),
        "title": result.get("name", ""),
        "poster_url_thumb": tmdb_poster_url(result.get("profile_path"), size="w185"),
        "department": department_label(result.get("known_for_department") or ""),
        "known_for": known_for[:KNOWN_FOR],
    }


def search(request):
    # An address with no words is a page inviting a search, not a search that found nothing.
    query = (request.GET.get("q") or "").strip()
    if query.startswith("@"):
        from users.views import search_profiles

        # The words, not the request: both halves of one address must read the same query.
        return search_profiles(request, query)
    if query.startswith("#"):
        # A hashtag opens the page of what is filed under it.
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
    # A pasted link is answered as one; words that merely look like an address are checked against
    # what is held, then searched as a title.
    pasted_a_link = query.lower().startswith(("http://", "https://"))
    reaches_out = may_reach_out(request)
    page = page_for_address(
        query,
        reader=request.user,
        client_ip=client_address(request),
        allow_fetch=pasted_a_link and reaches_out,
        may_catalogue=reaches_out,
    )
    if page:
        return redirect(page)
    if pasted_a_link:
        return render(
            request,
            "moviebuff/search_results.html",
            {"query": query, "active_type": kind or "all", "asked_for_a_link": True},
        )

    spend = (
        catalogue_search.budget_of(lambda: may_search(client_address(request)))
        if reaches_out
        else None
    )
    found = _find(request, query, kind, spend)
    hits = catalogue_search.rank(found.hits, query, held=_held(found.hits))
    results = [_card(hit) for hit in hits]
    page_obj, next_page_url = page_of(request, results, RESULTS_PER_PAGE)
    if not next_page_url and found.more and page_obj.number * RESULTS_PER_PAGE == len(results):
        # The screenful ends where what was read ends; the next is read when asked.
        next_page_url = continuation(request, page_obj.number + 1)
    # Directors and other titles cost a call per movie: only for the movies about to be shown.
    if reaches_out:
        _attach_movie_extras(page_obj.object_list)
    page_obj.object_list = warned_hits(list(page_obj.object_list), request.user)
    shelves = shelves_on(request.user, page_obj.object_list)
    for card in page_obj.object_list:
        card["shelves"] = shelves.get((card["kind"], card["tmdb_id"]), set())
    return paged_render(
        request,
        "moviebuff/search_results.html",
        "moviebuff/components/search_result_rows.html",
        {
            "page_obj": page_obj,
            "next_page_url": next_page_url,
            "query": query,
            "active_type": kind or "all",
            # Exact once everything within reach has been read; never TMDB's count, which includes
            # people.
            "result_count": len(results),
            "result_count_is_exact": not found.more,
            "accounts": _accounts(request, query, kind, page_obj.number),
            "people": _people(request, query, kind, page_obj.number, spend),
        },
    )


def _accounts(request, query, kind, number) -> list:
    """Name the accounts the words also match, above the first screenful of an unnarrowed search."""
    if kind or number != 1 or wants_page_fragment(request):
        return []
    return accounts_named(query)


def _people(request, query, kind, number, spend) -> list:
    """Name the people the words are, above the first screenful of an unnarrowed search."""
    if kind or number != 1 or wants_page_fragment(request):
        return []
    return _people_named(query, spend, PEOPLE_SHOWN)


def _people_named(query, spend, limit) -> list:
    """Return who the words plainly name, past the namesakes nobody means.

    Words ending on a year are a title, not a name. A ``spend`` of ``None`` asks TMDB nothing.
    """
    if catalogue_search.split_year(query)[1] is not None:
        return []
    if spend is None:
        results = catalogue_search.people_here(query)
    else:
        try:
            results = catalogue_search.tmdb_page(
                catalogue_search.PEOPLE, query, 1, language=get_language(), spend=spend
            )["results"]
        except (catalogue_search.OutOfBudget, requests.RequestException, ValueError):
            return []
    named = [hit for hit in results if catalogue_search.names_the_person(hit, query)]
    if not named:
        return []
    floor = catalogue_search.RAISED_POPULARITY_SHARE * max(map(catalogue_search.popularity, named))
    return [
        _card({**hit, "media_type": catalogue_search.PEOPLE})
        for hit in named
        if catalogue_search.popularity(hit) >= floor
    ][:limit]


def _find(request, query, kind, spend) -> catalogue_search.Found:
    """Read the search as far as the screenful asked for, and say what stopped it.

    Only a page not asked for lately costs the client a search; ``spend=None`` asks TMDB nothing.
    """
    if spend is None:
        # Read from the database, and so counted on the same budget: a scan of the catalogue.
        if not may_search(client_address(request)):
            messages.error(request, _("Too many searches at once. Wait a minute and try again."))
            return catalogue_search.Found(cut_short=True)
        return catalogue_search.find_here(query, kind, hidden=hidden_categories(request.user))
    try:
        found = catalogue_search.find(
            query,
            kind,
            wanted=page_number(request) * RESULTS_PER_PAGE,
            spend=spend,
            # TMDB answers in English unless told otherwise; this only says which translation to
            # show.
            language=get_language(),
            adult=Category.PORNOGRAPHY not in hidden_categories(request.user),
        )
    except (requests.RequestException, ValueError):
        messages.error(request, _("Search is unavailable right now. Please try again."))
        return catalogue_search.Found()
    if found.cut_short:
        messages.error(request, _("Too many searches at once. Wait a minute and try again."))
    return found


def _held(hits) -> set[tuple[str, int]]:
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
    movies = [card for card in cards if card["kind"] == "movie"]
    if not movies:
        return
    # attach_extras keys on ``id`` and writes onto each dict it is handed, so it gets a proxy per
    # movie.
    proxies = [{"id": card["tmdb_id"]} for card in movies]
    attach_extras(proxies)
    for card, extra in zip(movies, proxies, strict=True):
        card["directors"] = extra["directors"]
        card["alternative_titles"] = extra["alternative_titles"]


def _suggested(query, spend, adult) -> catalogue_search.Found:
    try:
        return catalogue_search.find(
            query, wanted=SUGGESTIONS, spend=spend, language=get_language(), adult=adult
        )
    except (requests.RequestException, ValueError):
        return catalogue_search.Found()


# Suggestions offered, and letters waited for: two letters match half the catalogue.
SUGGESTIONS = 6
SUGGEST_MIN_LENGTH = 3

# A budget of its own: typing asks once a pause, and must not spend the searches about to be made.
SUGGEST_RATELIMIT = 40


def suggest(request):
    """A handful of titles for the words in the search field, as they are typed.

    Too few words, a handle, a hashtag, a link or a client past its budget get an empty list.
    """
    query = " ".join((request.GET.get("q") or "").split())
    suggestions = []
    if len(query) >= SUGGEST_MIN_LENGTH and not query.startswith(("@", "#", "http://", "https://")):

        def allowed():
            return within_budget("search:suggest", client_address(request), SUGGEST_RATELIMIT)

        if may_reach_out(request):
            spend = catalogue_search.budget_of(allowed)
            found = _suggested(
                query, spend, Category.PORNOGRAPHY not in hidden_categories(request.user)
            )
            people = _people_named(query, spend, PEOPLE_SUGGESTED)
        elif allowed():
            found = catalogue_search.find_here(query, hidden=hidden_categories(request.user))
            people = _people_named(query, None, PEOPLE_SUGGESTED)
        else:
            found, people = catalogue_search.Found(), []
        hits = catalogue_search.rank(found.hits, query, held=_held(found.hits))[:SUGGESTIONS]
        # Whoever the words name comes first.
        titles = warned_hits([_card(hit) for hit in hits], request.user)
        suggestions = people + titles[: SUGGESTIONS - len(people)]
    log_in_url = (
        ""
        if may_reach_out(request)
        else log_in_first(f"{reverse('search')}?{urlencode({'q': query})}")
    )
    response = render(
        request,
        "moviebuff/components/search_suggestions.html",
        {"suggestions": suggestions, "query": query, "log_in_url": log_in_url},
    )
    patch_vary_headers(response, ["Accept-Language", "Cookie"])
    return response
