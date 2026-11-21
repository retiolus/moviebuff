"""A member saying what their server reported, when nothing here could place it.

Thin the way the panel's views are, and for the same reasons: whose connection this
is, what was sent, then a service, then back to the list. The list has a page of its
own rather than a section at the foot of the panel, because it is where a notification
and the account menu send a member, and an answer brings the next question up in the
same place. :func:`unplaced_choose` is the page for when a suggestion is wrong. It
asks TMDB during the request the way the site's own search does, under the same
budget.
"""

from __future__ import annotations

import requests
from django.contrib import messages
from django.contrib.auth.decorators import login_required
from django.http import Http404
from django.shortcuts import redirect, render
from django.urls import reverse
from django.utils.translation import get_language, ngettext
from django.utils.translation import gettext as _
from django.views.decorators.http import require_GET, require_POST

from connections import known_services, links, preparing, selectors, tasks, unplaced
from connections.forms import ConfirmEpisodesForm, FindTitleForm, NameTitleForm
from connections.models import InboxEvent
from connections.views import _back, _own
from fedi.services.tv import episode_code
from moviebuff import catalogue_search
from moviebuff.search import may_search
from moviebuff.throttle import client_address
from movies.utils import tmdb_poster_url
from tv.models import TvSeason
from tv.selectors import released_episodes_under

SEARCH_HITS = 10


def _to_sort():
    return redirect(reverse("unplaced_list"))


@login_required
@require_GET
def unplaced_list(request):
    """Ask a member about what their servers sent that nothing here could place.

    Only there while something waits: a member with no server has no such page,
    and one with nothing left is sent to the panel, which is also where the last
    answer lands with the message saying what it did.
    """
    connections = selectors.connections_of(request.user)
    if not connections:
        raise Http404
    rows = []
    for connection in connections:
        waiting = unplaced.read_unplaced(connection)
        if waiting.groups:
            tasks.queue_crossing(connection)
        if waiting.groups or waiting.others:
            rows.append(
                {
                    "connection": connection,
                    "service": known_services.service_named(connection.service),
                    "unplaced": waiting,
                }
            )
    if not rows:
        return redirect(f"{reverse('settings')}?tab=connections")
    return render(request, "connections/to_sort.html", {"rows": rows})


@login_required
@require_POST
def unplaced_confirm(request, pk):
    """Keep what a member confirmed these episodes are, and log what they watched."""
    connection = _own(request, pk)
    form = ConfirmEpisodesForm(request.POST)
    if not form.is_valid():
        messages.error(request, _("That choice could not be read. Nothing was changed."))
        return _to_sort()
    try:
        landed = links.confirm_episodes(
            connection=connection,
            pairs=form.cleaned_data["pair"],
            whole_season=form.cleaned_data["whole_season"],
        )
    except links.Refused as refusal:
        messages.error(request, str(refusal))
        return _to_sort()
    if not landed.linked:
        messages.info(request, _("That was no longer waiting. Nothing was changed."))
    elif landed.withdrawn and not landed.logged:
        messages.warning(
            request,
            _(
                "Linked. You had taken that viewing off your account: "
                "it waits below for your answer."
            ),
        )
    elif not landed.logged:
        messages.success(request, _("Linked. That was already on your account."))
    else:
        messages.success(
            request,
            ngettext(
                "Linked. %(count)s episode added to your account.",
                "Linked. %(count)s episodes added to your account.",
                landed.logged,
            )
            % {"count": landed.logged},
        )
    if landed.season_refused:
        messages.warning(
            request,
            _("These do not follow one numbering, so the rest of the season will keep asking you."),
        )
    return _to_sort()


@login_required
@require_POST
def unplaced_name(request, pk, event_pk):
    """Take the film or series a member picked, which a worker fetches if it is new here."""
    connection = _own(request, pk)
    item = links.item_holding(connection, event_pk)
    if item is None or not item.still_watched:
        messages.info(request, _("That was no longer waiting. Nothing was changed."))
        return _to_sort()
    form = NameTitleForm(request.POST)
    if not form.is_valid():
        messages.error(request, _("That choice could not be read. Nothing was changed."))
        return _to_sort()
    # Each of these has the worker ask TMDB about a number the client chose.
    if not may_search(client_address(request)):
        messages.error(request, _("That is a lot in one minute. Wait a moment and try again."))
    elif not tasks.queue_naming(connection, event_pk, form.cleaned_data["tmdb_id"]):
        messages.error(request, _("This server could not take that just now. Please try again."))
    elif item.watch.is_movie:
        messages.success(request, _("Noted. It will be on your account in a moment."))
    else:
        messages.success(request, _("Noted. Its episodes will be offered to you here in a moment."))
    return _to_sort()


@login_required
@require_POST
def unplaced_keep(request, pk, event_pk):
    """Write a title the entry rules held back, now that the member said yes to it."""
    connection = _own(request, pk)
    if not connection.events.filter(
        pk=event_pk, status=InboxEvent.UNRESOLVED, held__in=links.ANSWERABLE
    ).exists():
        messages.info(request, _("That was no longer waiting. Nothing was changed."))
    elif tasks.queue_keeping(connection, event_pk):
        messages.success(request, _("Noted. It will be on your account in a moment."))
    else:
        messages.error(request, _("This server could not take that just now. Please try again."))
    return _to_sort()


@login_required
@require_POST
def unplaced_set_aside(request, pk, event_pk):
    """Take something off the list without writing anything to the account."""
    if links.set_aside(connection=_own(request, pk), event_pk=event_pk):
        messages.success(request, _("Set aside. Nothing was added to your account."))
    else:
        messages.info(request, _("That was no longer waiting. Nothing was changed."))
    return _to_sort()


@login_required
@require_POST
def link_forget(request, pk, link_pk):
    """Forget a link. What it already added stays, and the message says where that goes."""
    connection = _own(request, pk)
    if links.unlink(connection=connection, link_pk=link_pk):
        messages.success(
            request,
            _(
                "Forgotten. Viewings it already added stay until you remove them from "
                "the title's page."
            ),
        )
    else:
        messages.info(request, _("That link was already gone."))
    return _back(connection)


@login_required
@require_GET
def unplaced_choose(request, pk, event_pk):
    """Offer the choice by hand: a search for a title, or the episodes of a known series."""
    connection = _own(request, pk)
    item = links.item_holding(connection, event_pk)
    if item is None or not item.still_watched:
        raise Http404
    watch = item.watch
    show = None if watch.is_movie else unplaced.show_of(connection, watch)
    context = {
        "connection": connection,
        "item": item,
        "watch": watch,
        "event_pk": event_pk,
        "code": item.code,
        "show": show,
    }
    if show is not None:
        context.update(_season_choice(request, show, item))
    else:
        context.update(_title_search(request, watch))
    return render(request, "connections/unplaced_choose.html", context)


def _season_choice(request, show, item) -> dict:
    seasons = list(show.seasons.order_by("season_number"))
    wanted = request.GET.get("season", "")
    season = next((s for s in seasons if str(s.season_number) == wanted), None)
    if season is None:
        season = _the_season_it_most_likely_is(show, item, seasons)
    episodes = released_episodes_under(season) if season is not None else []
    if season is not None and not season.episodes.exists() and may_search(client_address(request)):
        tasks.queue_opening(show, season.season_number)
    return {
        "seasons": seasons,
        "season": season,
        "episodes": [
            {
                "pair": f"{item.event.pk}:{episode.pk}",
                "code": episode_code(season.season_number, episode.episode_number),
                "name": episode.display_name,
            }
            for episode in sorted(episodes, key=lambda episode: episode.episode_number)
        ],
    }


def _the_season_it_most_likely_is(show, item, seasons) -> TvSeason | None:
    same_number = next((s for s in seasons if s.season_number == item.watch.season_number), None)
    return same_number or next((s for s in seasons if s.season_number > 0), None)


def _title_search(request, watch) -> dict:
    kind = "movie" if watch.is_movie else "tv"
    typed = "q" in request.GET
    form = FindTitleForm(
        request.GET if typed else None,
        initial={"q": watch.title if watch.is_movie else watch.series_title},
    )
    found = {"form": form, "hits": [], "searched": False, "cut_short": False, "failed": False}
    if not typed or not form.is_valid():
        return found
    spend = catalogue_search.budget_of(lambda: may_search(client_address(request)))
    try:
        answer = catalogue_search.find(
            form.cleaned_data["q"], kind, wanted=SEARCH_HITS, spend=spend, language=get_language()
        )
    except (requests.RequestException, ValueError):
        found["failed"] = True
        return found
    found["searched"] = True
    found["cut_short"] = answer.cut_short
    found["hits"] = [
        {**hit, "poster_url": tmdb_poster_url(hit["poster_path"])}
        for hit in map(preparing.candidate_from, answer.hits[:SEARCH_HITS])
    ]
    return found
