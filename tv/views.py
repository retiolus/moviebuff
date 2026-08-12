"""Pages and actions for the local TV catalogue: search, browse, shelve, log.

Single instance, zero wire. Nothing here builds or accepts ActivityPub — the
federation of a mark is Phase 2, gated. What a member does is stored and shown
locally, and read back through :mod:`tv.selectors`.
"""

import requests
from django.conf import settings
from django.contrib import messages
from django.contrib.auth.decorators import login_required
from django.db.models import Count
from django.http import Http404
from django.shortcuts import get_object_or_404, redirect, render
from django.utils.translation import gettext as _
from django.views.decorators.http import require_POST

from connectors.tmdb_connector import TMDbConnector
from moviebuff.pagination import page_of, paged_render
from movies.utils import tmdb_poster_url

from .forms import TvShelfForm, TvWatchForm
from .models import TvEpisode, TvSeason, TvShelf, TvShow, TvWatch, subject_field
from .selectors import (
    episode_logs,
    logged_watch,
    member_rating,
    season_progress,
    season_rating,
    shelf_state,
    shelved_shows,
    show_progress,
    show_rating,
    subject_reviews,
    watch_diary,
    watched_episode_counts,
)
from .services import (
    clear_shelf,
    ensure_season,
    ensure_show,
    quick_watch,
    set_shelf,
)

_LEVELS = {"show": TvShow, "season": TvSeason, "episode": TvEpisode}


# --- Browsing ---------------------------------------------------------------


def tv_home(request):
    """The TV landing: a way to search, and a member's own shelves to return to."""
    context = {}
    if request.user.is_authenticated:
        context["watching"] = _shelf_posters(shelved_shows(request.user, [TvShelf.WATCHING]))
        context["wishlist"] = _shelf_posters(shelved_shows(request.user, [TvShelf.WISHLIST]))
    return render(request, "tv/home.html", context)


def _shelf_posters(shelves):
    """Return the shows on a set of shelf rows, each with a poster URL for a card."""
    shows = []
    for shelf in shelves:
        show = shelf.show
        show.poster_url = tmdb_poster_url(show.tmdb_poster_path, size="w185")
        shows.append(show)
    return shows


def tv_search(request):
    """Search TMDB for a show. An address with no words is the landing, not a miss."""
    query = (request.GET.get("q") or "").strip()
    if not query:
        return redirect("tv_home")
    results = []
    try:
        results = TMDbConnector(api_key=settings.TMDB_API_KEY).search_tv(query)
    except (requests.RequestException, ValueError):
        messages.error(request, _("TV search is unavailable right now. Please try again."))
    for show in results:
        show["poster_url_thumb"] = tmdb_poster_url(show.get("poster_path"), size="w185")
    page_obj, next_page_url = page_of(request, results, 10)
    return paged_render(
        request,
        "tv/search_results.html",
        "tv/components/search_result_rows.html",
        {"page_obj": page_obj, "next_page_url": next_page_url, "query": query},
    )


def tv_tmdb_redirect(request, tmdb_id):
    """Take a TMDB show id to its local page, ingesting the show the first time."""
    show = ensure_show(tmdb_id)
    if show is None:
        raise Http404(_("That show could not be found."))
    return redirect("tv_show", show_id=show.id)


def tv_show(request, show_id):
    show = get_object_or_404(TvShow, id=show_id)
    if show.tmdb_id:
        show = ensure_show(show.tmdb_id) or show
    show.poster_url_large = tmdb_poster_url(show.tmdb_poster_path, size="w500")

    seasons = list(
        show.seasons.annotate(ingested=Count("episodes")).order_by("season_number")
    )
    watched_counts = watched_episode_counts(request.user, show)
    for season in seasons:
        season.watched_count = watched_counts.get(season.id, 0)
        # What TMDB says the season holds, not just the rows opened so far.
        season.episode_total = max(season.episode_count, season.ingested)
        season.poster_url = tmdb_poster_url(season.tmdb_poster_path, size="w185")

    watched, total = show_progress(request.user, show)
    direct_average, direct_count = member_rating(show)
    rolled, rolled_children = show_rating(show, direct=(direct_average, direct_count))
    return render(
        request,
        "tv/show_detail.html",
        {
            "show": show,
            "level": "show",
            "subject_id": show.id,
            "seasons": seasons,
            "state": shelf_state(request.user, show),
            "progress_watched": watched,
            "progress_total": total,
            "own_log": _own_log(request, show),
            "diary": _diary(request, show),
            "reviews": _reviews(request, show),
            "rating_direct_count": direct_count,
            "rating_shown": rolled if rolled is not None else direct_average,
            "rating_rolled_children": rolled_children,
        },
    )


def tv_season(request, show_id, season_number):
    # The show page owns show refresh; a season page refreshes only its own
    # episodes, so it stays one TMDB call at most.
    show = get_object_or_404(TvShow, id=show_id)
    season = ensure_season(show, season_number)
    if season is None:
        season = get_object_or_404(TvSeason, show=show, season_number=season_number)

    episodes = list(season.episodes.order_by("episode_number"))
    logs = episode_logs(request.user, season)
    for episode in episodes:
        episode.own_log = logs.get(episode.id)
        episode.still_url = tmdb_poster_url(episode.tmdb_still_path, size="w185")

    watched, total = season_progress(request.user, season)
    direct_average, direct_count = member_rating(season)
    rolled, rolled_children = season_rating(season, direct=(direct_average, direct_count))
    return render(
        request,
        "tv/season_detail.html",
        {
            "show": show,
            "season": season,
            "season_label": _season_label(season),
            "episodes": episodes,
            "level": "season",
            "subject_id": season.id,
            "state": shelf_state(request.user, season),
            "progress_watched": watched,
            "progress_total": total,
            "own_log": _own_log(request, season),
            "diary": _diary(request, season),
            "reviews": _reviews(request, season),
            "rating_direct_count": direct_count,
            "rating_shown": rolled if rolled is not None else direct_average,
            "rating_rolled_children": rolled_children,
        },
    )


def tv_episode(request, episode_id):
    episode = get_object_or_404(
        TvEpisode.objects.select_related("season", "season__show"), id=episode_id
    )
    episode.still_url = tmdb_poster_url(episode.tmdb_still_path, size="w300")
    direct_average, direct_count = member_rating(episode)
    return render(
        request,
        "tv/episode_detail.html",
        {
            "episode": episode,
            "season": episode.season,
            "show": episode.season.show,
            "level": "episode",
            "subject_id": episode.id,
            "state": shelf_state(request.user, episode),
            "own_log": _own_log(request, episode),
            "diary": list(_diary(request, episode)),
            "reviews": _reviews(request, episode),
            "rating_direct_count": direct_count,
            "rating_shown": direct_average,
            "rating_rolled_children": False,
        },
    )


# --- Shelf and log actions --------------------------------------------------


@login_required
@require_POST
def tv_set_shelf(request, level, subject_id):
    subject = _get_subject(level, subject_id)
    form = TvShelfForm(request.POST)
    if form.is_valid():
        set_shelf(request.user, subject, form.cleaned_data["state"])
    else:
        messages.error(request, _("That shelf change could not be applied."))
    return redirect(_subject_url(subject))


@login_required
@require_POST
def tv_clear_shelf(request, level, subject_id):
    subject = _get_subject(level, subject_id)
    clear_shelf(request.user, subject)
    return redirect(_subject_url(subject))


@login_required
@require_POST
def tv_quick_watch(request, level, subject_id):
    """Log a viewing dated today, the one-tap way to tick off an episode."""
    subject = _get_subject(level, subject_id)
    quick_watch(request.user, subject)
    return redirect(_subject_url(subject))


@login_required
def tv_log(request, level, subject_id):
    """Log, rate or review a subject, reopening the member's entry if it has one."""
    subject = _get_subject(level, subject_id)
    entry = logged_watch(subject, request.user) or TvWatch(
        user=request.user, **{subject_field(subject): subject}
    )
    return _log_viewing(request, subject, entry)


@login_required
def tv_edit_watch(request, watch_id):
    entry = get_object_or_404(TvWatch, id=watch_id, user=request.user)
    return _log_viewing(request, entry.subject, entry)


@login_required
@require_POST
def tv_delete_watch(request, watch_id):
    entry = get_object_or_404(TvWatch, id=watch_id, user=request.user)
    subject = entry.subject
    entry.delete()
    messages.success(request, _("Viewing removed."))
    return redirect(_subject_url(subject))


def _log_viewing(request, subject, entry):
    """Create or correct one log entry through the log form."""
    if request.method == "POST":
        form = TvWatchForm(request.POST, instance=entry)
        if form.is_valid():
            form.save()
            messages.success(request, _("Your log has been saved."))
            return redirect(_subject_url(subject))
        messages.error(request, _("Your log could not be saved, please check the form."))
    else:
        form = TvWatchForm(instance=entry)
    return render(
        request,
        "tv/log_watch.html",
        {
            "form": form,
            "subject_label": _subject_label(subject),
            "back_url": _subject_url(subject),
        },
    )


# --- Helpers ----------------------------------------------------------------


def _get_subject(level, subject_id):
    model = _LEVELS.get(level)
    if model is None:
        raise Http404("Unknown subject level")
    return get_object_or_404(model, pk=subject_id)


def _subject_url(subject):
    return subject.get_absolute_url()


def _season_label(season):
    """Return a season's display name: its own, else 'Specials' or 'Season N'."""
    if season.name:
        return season.name
    if season.season_number == 0:
        return _("Specials")
    return _("Season %(number)s") % {"number": season.season_number}


def _subject_label(subject):
    if isinstance(subject, TvEpisode):
        season = subject.season
        return f"{season.show.title} · S{season.season_number}E{subject.episode_number}"
    if isinstance(subject, TvSeason):
        return f"{subject.show.title} · {_season_label(subject)}"
    return subject.title


def _own_log(request, subject):
    return logged_watch(subject, request.user) if request.user.is_authenticated else None


def _diary(request, subject):
    return watch_diary(subject, request.user) if request.user.is_authenticated else []


def _reviews(request, subject):
    exclude = request.user if request.user.is_authenticated else None
    return subject_reviews(subject, exclude_user=exclude)
