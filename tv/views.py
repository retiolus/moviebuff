"""Pages and actions for the local TV catalogue: browse, shelve, log.

What a member does is stored and shown locally and read back through
:mod:`tv.selectors`; federating it is done by :mod:`tv.services.publishing`, not here.
These pages also answer a peer that dereferences a subject: the same address
returns the show, season or episode itself when asked for it as ActivityPub,
served from what is already known so a peer's request sets off no TMDB call —
the way :func:`movies.views.movie_details` does. Finding a show is the one
catalogue search at :mod:`moviebuff.search`, shared with the movies.
"""

from django.conf import settings
from django.contrib import messages
from django.contrib.auth.decorators import login_required
from django.db.models import Count
from django.http import Http404, HttpResponse, JsonResponse
from django.shortcuts import get_object_or_404, redirect, render
from django.urls import reverse
from django.utils import formats, timezone
from django.utils.translation import gettext as _
from django.views.decorators.http import require_POST
from django.views.decorators.vary import vary_on_headers

from fedi.audience import shown_as
from fedi.circle import circle_on, circle_rating, followed_places, led_by
from fedi.selectors import NO_STRIP, note_address, strips_for
from fedi.services.tv import WIRE_STATE_DISPLAY, episode_code, tv_ap_object
from fedi.utils import absolute_url, wants_activitypub
from fedi.utils_actor import actor_of
from fedi.utils_remote import peer_link, remote_profile_url
from fedi.views import acting_actor
from moviebuff.facts import show_facts
from moviebuff.pagination import (
    REVIEWS_PER_PAGE,
    opening_slice,
    page_of,
    paged_render,
)
from moviebuff.rating_scopes import rating_scopes
from moviebuff.search import out_of_budget
from moviebuff.shelf_rows import (
    ask_first,
    asks_before_retracting,
    retract_answer,
    stated_at,
    tell_retracted,
)
from moviebuff.throttle import client_address, log_in_first, may_reach_out
from moviebuff.viewing_dates import Precision
from moviebuff.viewings import (
    NOTHING_CHANGED,
    POSTED_AGAIN,
    SOURCE_MANUAL,
    BeforeTheFirst,
    NotOutYet,
    before_the_first,
    grade_holder,
)
from moviebuff.visibility import WatchAgainForm, default_for
from movies.utils import tmdb_poster_url

from .forms import TvCatchUpForm, TvMarkWatchedForm, TvProgressForm, TvWatchForm
from .models import PROVIDER_TMDB, TvEpisode, TvProgress, TvSeason, TvShow, TvWatch, subject_field
from .selectors import (
    claims_whole,
    episode_logs,
    episodes_to_catch_up,
    in_watchlist,
    logged_watch,
    member_rating,
    new_episodes_for,
    own_rating,
    progress_entry,
    progress_includes_specials,
    progress_state,
    remote_rating,
    remote_reviews,
    resolve_subject,
    season_progress,
    show_progress,
    subject_history,
    subject_reviews,
    watch_diary,
    watched_episode_counts,
    watchlist_entry,
)
from .services.catalogue import ensure_season, ensure_show
from .services.completion import finished_on
from .services.entries import (
    catch_up,
    delete_viewing,
    log_viewing,
    mark_watched,
    set_standing,
    tick,
)
from .services.progress import clear_progress
from .services.removals import old_post_under, old_post_unticked, unmark_watched
from .services.title_page import (
    episode_more_at,
    episode_where_to_watch,
    external_ids_of,
    season_more_at,
    season_where_to_watch,
    show_more_at,
    show_where_to_watch,
    tv_rating_strip,
    tv_ratings_fetch,
)
from .services.viewings import has_aired
from .services.watchlist import clear_watchlist, set_watchlist
from .spoilers import spoiler_on

_LEVELS = {"show": TvShow, "season": TvSeason, "episode": TvEpisode}


def _not_out_yet(request, subject):
    """Turn away a viewing or a standing on something the catalogue has not released yet.

    The pages already hide every way in, so reaching this means a form left open
    past an air date, a stale cache or a hand-made POST. Refusing here is what
    makes the rule a rule rather than a decoration: the picker learned the same
    lesson one level down, where a box checked on a stale season page could log a
    viewing of an episode that had not been broadcast.

    Returns the redirect to send back, or ``None`` when there is nothing to
    refuse — so a caller reads ``if response := _not_out_yet(...)``.
    """
    if has_aired(subject):
        return None
    messages.error(request, _("This is not out yet."))
    return redirect(_subject_url(subject))


def _wants_ap(request):
    """Whether this request is a peer dereferencing the subject, not a reader."""
    return settings.ACTIVITYPUB_ENABLED and wants_activitypub(request)


def _ap_document(subject, level):
    """Return the subject as an ActivityPub object, telling caches it varies on Accept."""
    response = JsonResponse(tv_ap_object(subject, level), content_type="application/activity+json")
    response["Vary"] = "Accept"
    return response


# --- Browsing ---------------------------------------------------------------


def tv_tmdb_redirect(request, tmdb_id):
    """Take a TMDB show id to its local page, ingesting the show the first time.

    The id is the client's to choose, so ingesting one this server has never held
    is an outbound call a client can set off by counting: a visitor is asked to
    sign in first, and a member spends from the budget a search spends. A show
    already here is found without leaving the building and costs nothing; it is
    handed on however stale it looks, because the page it lands on refreshes what
    it shows anyway, and a refresh nobody is reading is not worth a client's
    say-so.
    """
    show = resolve_subject(PROVIDER_TMDB, tmdb_id)
    if show is None:
        if not may_reach_out(request):
            return redirect(log_in_first(request.get_full_path()))
        if response := out_of_budget(request):
            return response
        show = ensure_show(tmdb_id)
    if show is None:
        raise Http404(_("That show could not be found."))
    return redirect("tv_show", show_id=show.id)


@vary_on_headers("Accept")
def tv_show(request, show_id):
    show = get_object_or_404(TvShow, id=show_id)
    # A peer dereferencing the show is answered from what is known — before any
    # refresh, so its request never sets off a TMDB call.
    if _wants_ap(request):
        return _ap_document(show, "show")
    # A HEAD only asks whether the address stands (NeoDB sends one before reading a
    # title it was handed): answered from the row, never with a TMDB refresh.
    if request.method == "HEAD":
        return HttpResponse()
    if show.tmdb_id and may_reach_out(request):
        show = ensure_show(show.tmdb_id) or show
    show.poster_url_large = tmdb_poster_url(show.tmdb_poster_path, size="w500")

    seasons = list(show.seasons.annotate(ingested=Count("episodes")).order_by("season_number"))
    watched_counts = watched_episode_counts(request.user, show)
    for season in seasons:
        season.watched_count = watched_counts.get(season.id, 0)
        # What TMDB says the season holds, not just the rows opened so far.
        season.episode_total = max(season.episode_count, season.ingested)
        season.poster_url = tmdb_poster_url(season.tmdb_poster_path, size="w185")

    watched, total = show_progress(request.user, show)
    state = progress_state(request.user, show)
    circle = _circle(request, show)
    ids = external_ids_of(show)
    return render(
        request,
        "tv/show_detail.html",
        {
            "show": show,
            "canonical_url": absolute_url(show.get_absolute_url()),
            "level": "show",
            "subject_id": show.id,
            "seasons": seasons,
            "state": state,
            "in_watchlist": in_watchlist(request.user, show),
            **_retract_flags(request.user, show),
            "progress_watched": watched,
            "progress_total": total,
            # Every episode announced, out or not, unlike the progress measured against what is out.
            "episode_count": sum(
                season.episode_total
                for season in seasons
                if season.season_number or progress_includes_specials(request.user)
            ),
            "own_log": _own_log(request, show),
            "own_rating": own_rating(request.user, show),
            "history": subject_history(show, request.user),
            **_review_slices(request, show, "show", circle["circle"]),
            **circle,
            **_ratings(show),
            "ratings_url": _ratings_url(request, "show", show),
            "more_at": show_more_at(show, ids),
            "where_to_watch": show_where_to_watch(show, ids, request.user),
            "facts": show_facts(show),
            **tv_rating_strip(show, "show"),
            **_mark_context(request.user, show, state, watched, total),
        },
    )


@vary_on_headers("Accept")
def tv_season(request, show_id, season_number):
    # The show page owns show refresh; a season page refreshes only its own
    # episodes, so it stays one TMDB call at most.
    show = get_object_or_404(TvShow, id=show_id)
    if _wants_ap(request):
        season = get_object_or_404(TvSeason, show=show, season_number=season_number)
        return _ap_document(season, "season")
    if may_reach_out(request):
        season = ensure_season(show, season_number, opened=True)
    else:
        season = TvSeason.objects.filter(show=show, season_number=season_number).first()
        if season is None and show.tmdb_id:
            # Not read from TMDB yet: a member opening it would have it read.
            return redirect(log_in_first(request.get_full_path()))
    if season is None:
        season = get_object_or_404(TvSeason, show=show, season_number=season_number)

    episodes = list(season.episodes.order_by("episode_number"))
    logs = episode_logs(request.user, season)
    for episode in episodes:
        episode.own_log = logs.get(episode.id)
        episode.aired = has_aired(episode)
        episode.still_url = tmdb_poster_url(episode.tmdb_still_path, size="w185")

    watched, total = season_progress(request.user, season)
    state = progress_state(request.user, season)
    circle = _circle(request, season)
    show_ids = external_ids_of(show)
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
            "state": state,
            "in_watchlist": in_watchlist(request.user, season),
            **_retract_flags(request.user, season),
            "progress_watched": watched,
            "progress_total": total,
            "episode_count": max(season.episode_count, len(episodes)),
            "own_log": _own_log(request, season),
            "own_rating": own_rating(request.user, season),
            "history": subject_history(season, request.user),
            **_review_slices(request, season, "season", circle["circle"]),
            **circle,
            **_ratings(season),
            "ratings_url": _ratings_url(request, "season", season),
            "more_at": season_more_at(season, show_ids),
            "where_to_watch": season_where_to_watch(season, show_ids, request.user),
            **tv_rating_strip(season, "season"),
            **_mark_context(request.user, season, state, watched, total),
        },
    )


@vary_on_headers("Accept")
def tv_episode(request, episode_id):
    episode = get_object_or_404(
        TvEpisode.objects.select_related("season", "season__show"), id=episode_id
    )
    if _wants_ap(request):
        return _ap_document(episode, "episode")
    # An episode's credits come with its season: one read before they were asked
    # for is read once more, which is what an episode opened straight from a
    # link, its season never visited since, needs to show them.
    show = episode.season.show
    if not episode.season.credits_read and show.tmdb_id and may_reach_out(request):
        ensure_season(show, episode.season.season_number, opened=True)
        episode.refresh_from_db()
    episode.still_url = tmdb_poster_url(episode.tmdb_still_path, size="w300")
    circle = _circle(request, episode)
    show_ids = external_ids_of(show)
    return render(
        request,
        "tv/episode_detail.html",
        {
            "episode": episode,
            "season": episode.season,
            "season_label": _season_label(episode.season),
            "episode_code": _episode_code(episode),
            "show": episode.season.show,
            "level": "episode",
            "subject_id": episode.id,
            "state": None,
            "in_watchlist": False,
            **_retract_flags(request.user, episode),
            "not_out": not has_aired(episode),
            "own_log": _own_log(request, episode),
            "own_rating": own_rating(request.user, episode),
            "history": subject_history(episode, request.user),
            **_review_slices(request, episode, "episode", circle["circle"]),
            **circle,
            **_ratings(episode),
            "ratings_url": _ratings_url(request, "episode", episode),
            "more_at": episode_more_at(episode, show_ids),
            "where_to_watch": episode_where_to_watch(episode, show_ids, request.user),
            **tv_rating_strip(episode, "episode"),
            **_mark_context(request.user, episode, None, 0, 0),
        },
    )


def tv_ratings(request, level, subject_id):
    """Fetch and cache a TV subject's external badges, returning just the strip.

    HTMX asks this once the page is up, so a show or episode page never waits on
    Rotten Tomatoes or TMDB; a reader without script keeps what the page showed.
    """
    subject = _get_subject(level, subject_id)
    badges = tv_ratings_fetch(
        subject, level, client_ip=client_address(request), reach_out=may_reach_out(request)
    )
    return render(
        request,
        "moviebuff/components/rating_badges.html",
        {"rating_badges": badges, "ratings_warm": True},
    )


# --- Shelf and log actions --------------------------------------------------


@login_required
@require_POST
def tv_set_progress(request, level, subject_id):
    """Set where the member stands on a show or a season, by hand."""
    subject = _get_container(level, subject_id)
    # "Watching" and "Dropped" both describe a run under way, which is not
    # something a series nobody could have started yet can be in. Clearing a
    # standing stays open either way: taking something back is never a claim.
    form = TvProgressForm(request.POST)
    if form.is_valid():
        try:
            set_standing(request.user, subject, form.cleaned_data["state"])
        except NotOutYet:
            return _not_out_yet(request, subject)
    else:
        messages.error(request, _("That change could not be applied."))
    return redirect(_subject_url(subject))


@login_required
@require_POST
def tv_clear_progress(request, level, subject_id):
    """Take back the standing the member typed, and say what is left standing.

    The ticked episodes survive the clearing and are counted again, so a member
    who had ticked any lands on the same badge they just cleared — theirs now
    gone, the count's in its place. The card cannot show that difference, and a
    press whose whole result is invisible reads as a press that did nothing. So
    it is said in words instead.
    """
    subject = _get_container(level, subject_id)
    forget = retract_answer(request, asks_before_retracting(progress_entry(request.user, subject)))
    if forget is None:
        return ask_first(request, reverse("tv_retract", args=["progress", level, subject_id]))
    clear_progress(request.user, subject, forget=forget)
    if "keep" in request.POST or "forget" in request.POST:
        tell_retracted(request, forget)
    elif progress_state(request.user, subject):
        messages.success(
            request,
            _(
                "Your tracking is cleared. The episodes you ticked still count, "
                "and say where you stand."
            ),
        )
    else:
        messages.success(request, _("Your tracking is cleared."))
    return redirect(_subject_url(subject))


@login_required
def tv_retract(request, axis, level, subject_id):
    """The page asking whether an old gesture's post goes with it; its answer goes to the press."""
    subject = _get_container(level, subject_id)
    entry, press = _AXES.get(axis, (None, None))
    if entry is None:
        raise Http404("No such shelf")
    if request.method == "POST":
        return press(request, level, subject_id)
    row = entry(request.user, subject)
    if not asks_before_retracting(row):
        raise Http404("Nothing here needs confirming")
    label = _subject_label(subject)
    if axis == "watchlist":
        title = _("Take it off your watchlist")
        question = _("Take %(label)s off your watchlist?") % {"label": label}
    else:
        title = _("Clear your tracking")
        question = _("Clear your tracking of %(label)s?") % {"label": label}
    return _retract_page(
        request,
        subject,
        action=reverse("tv_retract", args=[axis, level, subject_id]),
        title=title,
        question=question,
        posted=stated_at(row),
    )


def _retract_page(request, subject, *, action, title, question, posted, carried=()):
    """Render the keep-or-delete page for a series."""
    return render(
        request,
        "moviebuff/retract_confirm.html",
        {
            "action": action,
            "stylesheet": "tv/tv.css",
            "title": title,
            "question": question,
            "published_on": formats.date_format(timezone.localtime(posted), "DATE_FORMAT"),
            "back_url": _subject_url(subject),
            "trail": _subject_trail(subject),
            "carried": carried,
        },
    )


def _retract_flags(user, subject):
    """Whether each axis asks before it lets go, for the card to draw the right control.

    Read here rather than in the template, because the answer is about the row's
    age and the note it published — neither of which a template has any business
    working out.

    ``progress_is_typed`` answers the question before that one: whether there is
    a standing to take back at all. A standing a count put there is nobody's
    sentence — the ticked episodes underneath are the statement — so clearing it
    deletes a row that :func:`~tv.services.progress.clear_progress` recreates from the
    same ticks in the same breath. The card offered that, and pressing it moved
    nothing, however many times it was pressed.
    """
    if not user.is_authenticated:
        return {
            "watched_today": False,
            "watchlist_asks": False,
            "progress_asks": False,
            "watched_asks": False,
            "progress_is_typed": False,
        }
    progress = progress_entry(user, subject)
    today = timezone.localdate()
    return {
        "watched_today": any(
            watch.watched_precision == Precision.DAY
            and timezone.localdate(watch.watched_date) == today
            for watch in TvWatch.objects.filter(user=user, **{subject_field(subject): subject})
        ),
        "watchlist_asks": asks_before_retracting(watchlist_entry(user, subject)),
        "progress_asks": asks_before_retracting(progress),
        "watched_asks": old_post_under(user, subject) is not None,
        "progress_is_typed": progress is not None and not progress.derived,
    }


@login_required
@require_POST
def tv_watchlist_add(request, level, subject_id):
    """Put a show or a season on the member's watchlist — the intention axis."""
    subject = _get_container(level, subject_id)
    set_watchlist(request.user, subject)
    return redirect(_subject_url(subject))


@login_required
@require_POST
def tv_watchlist_remove(request, level, subject_id):
    """Take a show or a season off the watchlist, asking first about an old post."""
    subject = _get_container(level, subject_id)
    forget = retract_answer(request, asks_before_retracting(watchlist_entry(request.user, subject)))
    if forget is None:
        return ask_first(request, reverse("tv_retract", args=["watchlist", level, subject_id]))
    clear_watchlist(request.user, subject, forget=forget)
    tell_retracted(request, forget)
    return redirect(_subject_url(subject))


_AXES = {
    "watchlist": (watchlist_entry, tv_watchlist_remove),
    "progress": (progress_entry, tv_clear_progress),
}


@login_required
@require_POST
def tv_quick_watch(request, level, subject_id):
    """Log a viewing dated today, the one-tap way to tick off an episode."""
    subject = _get_subject(level, subject_id)
    try:
        if tick(request.user, subject) is None:
            messages.info(request, NOTHING_CHANGED)
    except NotOutYet:
        return _not_out_yet(request, subject)
    return _back_from(request, subject)


@login_required
def tv_watch_again(request, level, subject_id):
    """Log a rewatch of a subject on another day."""
    subject = _get_subject(level, subject_id)
    if logged_watch(subject, request.user) is None:
        return redirect("tv_mark_watched", level=level, subject_id=subject_id)
    form = WatchAgainForm(
        request.POST or None,
        initial={"visibility": default_for(request.user)},
        reader=request.user,
    )
    if request.method == "POST" and form.is_valid():
        again = TvWatch(
            user=request.user,
            watched_date=form.cleaned_data["watched_date"],
            watched_precision=form.cleaned_data["watched_precision"],
            visibility=form.cleaned_data["visibility"] or default_for(request.user),
            **{subject_field(subject): subject},
        )
        try:
            written = log_viewing(
                request.user,
                again,
                was=None,
                announce=form.cleaned_data.get("announce", False),
            )
        except BeforeTheFirst as refused:
            form.add_error("watched_date", before_the_first(refused))
        else:
            if written is None:
                messages.info(request, NOTHING_CHANGED)
            else:
                messages.success(request, _("Your log has been saved."))
            return redirect(_subject_url(subject))
    return render(
        request,
        "moviebuff/watch_again.html",
        {
            "form": form,
            "action": reverse("tv_watch_again", args=[level, subject_id]),
            "stylesheet": "tv/tv.css",
            "subject_label": _subject_label(subject),
            "trail": _subject_trail(subject),
        },
    )


@login_required
def tv_log(request, level, subject_id):
    """Log, rate or review a subject, reopening the member's entry if it has one."""
    subject = _get_subject(level, subject_id)
    entry = logged_watch(subject, request.user)
    # An entry already on the books is always reachable: the rule is about making
    # a claim on something unreleased, not about trapping one already made — a
    # date pushed back by the broadcaster must not lock a member out of their own
    # log.
    if entry is None and (refusal := _not_out_yet(request, subject)):
        return refusal
    if entry is None:
        moment, precision = finished_on(request.user, subject) or (None, Precision.DAY)
        entry = TvWatch(
            user=request.user,
            watched_date=moment,
            watched_precision=precision,
            **{subject_field(subject): subject},
        )
    return _log_viewing(request, subject, entry)


@login_required
def tv_edit_watch(request, watch_id):
    entry = get_object_or_404(TvWatch, id=watch_id, user=request.user)
    return _log_viewing(request, entry.subject, entry)


@login_required
def tv_delete_watch(request, watch_id):
    """Take one viewing out of the history, asking first about an old post."""
    gone = TvWatch.all_viewings.filter(id=watch_id, user=request.user, removed_at__isnull=False)
    if request.method == "POST" and gone.exists():
        return redirect(_subject_url(gone.get().subject))
    entry = get_object_or_404(TvWatch, id=watch_id, user=request.user)
    asks = asks_before_retracting(entry)
    if request.method != "POST":
        if not asks:
            raise Http404("Nothing here needs confirming")
        return _retract_page(
            request,
            entry.subject,
            action=reverse("tv_delete_watch", args=[entry.id]),
            title=_("Remove from watched"),
            question=_("Take %(label)s out of your viewings?")
            % {"label": _subject_label(entry.subject)},
            posted=stated_at(entry),
        )
    forget = retract_answer(request, asks)
    if forget is None:
        return ask_first(request, reverse("tv_delete_watch", args=[entry.id]))
    delete_viewing(entry, forget=forget)
    if "keep" in request.POST or "forget" in request.POST:
        tell_retracted(request, forget)
    else:
        messages.success(request, _("Viewing removed."))
    return redirect(_subject_url(entry.subject))


@login_required
def tv_mark_watched(request, level, subject_id):
    """Mark a subject watched, its episodes picked season by season, or one by one.

    The film log modal carried up the tree: a show offers its seasons, a season its
    episodes, each ticked when already watched — and, when first marked watched, every season
    but the specials. Saving logs the checked ones and clears the rest; the one
    viewing on the subject is what federates, the episodes riding under it silently.
    Served as a full page as well, so marking watched works with no script.
    """
    subject = _get_subject(level, subject_id)
    held = logged_watch(subject, request.user)
    if held is None and (refusal := _not_out_yet(request, subject)):
        return refusal
    # A row's Edit loads the picker into a dialog through HTMX; every other way in
    # gets the whole page, which is what a plain browser and a form re-render need.
    in_dialog = bool(request.headers.get("HX-Request"))
    # The dialog shares its page with the page's own picker, whose labels would
    # otherwise tick the boxes of whichever form came first.
    auto_id = "dialog_%s" if in_dialog else "id_%s"
    if request.method == "POST":
        form = TvMarkWatchedForm(
            request.POST,
            initial=_mark_initial(request.user, subject, held),
            reader=request.user,
            logged=held is not None,
            auto_id=auto_id,
        )
        if form.is_valid():
            watched, unwatched = _picked_episodes(request, subject)
            posted = old_post_unticked(request.user, unwatched)
            forget = retract_answer(request, posted is not None)
            if forget is None:
                carried = [
                    (name, value)
                    for name, values in request.POST.lists()
                    if name in _PICKER_FIELDS or name in form.fields
                    for value in values
                ]
                return _retract_page(
                    request,
                    subject,
                    action=reverse("tv_mark_watched", args=[level, subject_id]),
                    title=_("Remove from watched"),
                    question=_("Take the cleared episodes out of your viewings?"),
                    posted=posted,
                    carried=carried,
                )
            written = mark_watched(
                request.user,
                subject,
                forget=forget,
                announce=form.cleaned_data.get("announce", False),
                episodes_watched=watched,
                episodes_unwatched=unwatched,
                watched_date=form.cleaned_data["watched_date"],
                watched_precision=form.cleaned_data["watched_precision"],
                rating=form.cleaned_data["rating"],
                review=form.cleaned_data["review"],
                spoiler=form.cleaned_data["spoiler"],
                visibility=form.cleaned_data["visibility"],
            )
            if written is None:
                messages.info(request, NOTHING_CHANGED)
                return _back_from(request, subject)
            # What the standing came to, not what the button was called: a
            # member who cleared most of the boxes was told "Marked as watched"
            # over a season the count had left part way through.
            if progress_state(request.user, subject) == TvProgress.WATCHED:
                messages.success(request, _("Marked as watched."))
            else:
                messages.success(request, _("Your viewing has been saved."))
            if (
                held is not None
                and held.activity_id
                and form.cleaned_data["visibility"] not in ("", held.visibility)
            ):
                messages.warning(request, POSTED_AGAIN)
            return _back_from(request, subject)
        messages.error(request, _("Your viewing could not be saved, please check the form."))
    else:
        # A show's season list is refreshed here so a season aired since the last
        # visit is offered; a season refreshes its own episodes so the picker is
        # complete even when it is opened before the season page.
        if isinstance(subject, TvShow) and subject.tmdb_id:
            subject = ensure_show(subject.tmdb_id) or subject
        elif isinstance(subject, TvSeason):
            ensure_season(subject.show, subject.season_number)
        form = TvMarkWatchedForm(
            initial=_mark_initial(request.user, subject, held),
            reader=request.user,
            logged=held is not None,
            auto_id=auto_id,
        )
    return render(
        request,
        "tv/components/mark_watched_form.html" if in_dialog else "tv/mark_watched.html",
        {
            "form": form,
            "level": level,
            "subject_id": subject_id,
            "subject_label": _subject_label(subject),
            "trail": _subject_trail(subject),
            "children": mark_children(request.user, subject),
            "back_url": _subject_url(subject),
            "in_dialog": in_dialog,
        },
    )


@login_required
def tv_catch_up(request, level, subject_id):
    """Tick off what aired since a show or a season was marked watched.

    Only those episodes, each ticked and free to untick: somebody who saw the
    first of three new ones had not caught up on the season. The page's dialog
    loads this through HTMX; on its own it is the page a plain browser gets.
    """
    subject = _get_container(level, subject_id)
    if request.method == "GET" and may_reach_out(request):
        _read_unopened_seasons(subject)
    episodes = episodes_to_catch_up(request.user, subject)
    in_dialog = bool(request.headers.get("HX-Request"))
    auto_id = "catch_up_%s" if in_dialog else "id_%s"
    if request.method == "POST":
        form = TvCatchUpForm(request.POST, reader=request.user, auto_id=auto_id)
        chosen = set(request.POST.getlist("episode"))
        picked = [episode for episode in episodes if str(episode.pk) in chosen]
        if form.is_valid() and not picked:
            form.add_error(None, _("Tick the episodes you watched."))
        if form.is_valid():
            catch_up(
                request.user,
                picked,
                watched_date=form.cleaned_data["watched_date"],
                visibility=form.cleaned_data["visibility"],
                announce=form.cleaned_data.get("announce", False),
            )
            messages.success(request, _("Your viewing has been saved."))
            return redirect(_subject_url(subject))
    else:
        chosen = {str(episode.pk) for episode in episodes}
        form = TvCatchUpForm(
            initial={
                "visibility": default_for(request.user),
                "watched_date": timezone.now(),
                "watched_precision": Precision.DAY,
            },
            reader=request.user,
            auto_id=auto_id,
        )
    rows = [
        {
            "value": episode.pk,
            "code": episode_code(episode.season.season_number, episode.episode_number),
            "name": episode.display_name,
            "checked": str(episode.pk) in chosen,
        }
        for episode in episodes
    ]
    context = {
        "form": form,
        "level": level,
        "subject_id": subject_id,
        "subject_label": _subject_label(subject),
        "trail": _subject_trail(subject),
        "rows": rows,
        "back_url": _subject_url(subject),
        "in_dialog": in_dialog,
    }
    template = "tv/components/catch_up_form.html" if in_dialog else "tv/catch_up.html"
    return render(request, template, context)


def _read_unopened_seasons(subject):
    """Read the episodes of a season that has aired but was never opened.

    The count the banner gives includes them, from the season's declared size;
    the dialog lists rows, and would otherwise come up short of its own banner.
    """
    seasons = [subject] if isinstance(subject, TvSeason) else subject.seasons.all()
    today = timezone.localdate()
    for season in seasons:
        if season.air_date and season.air_date <= today and not season.episodes.exists():
            ensure_season(season.show, season.season_number)


@login_required
def tv_unmark_watched(request, level, subject_id):
    """Take a subject out of watched with everything under it, asking first about an old post."""
    subject = _get_subject(level, subject_id)
    posted = old_post_under(request.user, subject)
    here = reverse("tv_unmark_watched", args=[level, subject_id])
    came_from = [("from", "season")] if request.GET.get("from") == "season" else []
    if request.method != "POST":
        if posted is None:
            raise Http404("Nothing here needs confirming")
        label = _subject_label(subject)
        return _retract_page(
            request,
            subject,
            action=here,
            title=_("Remove from watched"),
            question=_("Remove %(label)s from watched?") % {"label": label},
            posted=posted,
            carried=came_from,
        )
    forget = retract_answer(request, posted is not None)
    if forget is None:
        season = "?from=season" if request.POST.get("from") == "season" else ""
        return ask_first(request, here + season)
    unmark_watched(request.user, subject, forget=forget)
    if "keep" in request.POST or "forget" in request.POST:
        tell_retracted(request, forget)
    else:
        messages.success(request, _("Taken off."))
    return _back_from(request, subject)


# Sent again with the answer when clearing a picker's boxes asks first.
_PICKER_FIELDS = {"episode", "season", "date_order", "from"}


def _picked_episodes(request, subject):
    """Resolve the picker's checkboxes into the episodes to tick and to clear.

    A checked season is ingested so its episodes exist to tick; an unchecked one is
    read from the rows already there, so clearing it costs no TMDB call.
    """
    if isinstance(subject, TvShow):
        chosen = set(request.POST.getlist("season"))
        today = timezone.localdate()
        watched, unwatched = [], []
        for season in subject.seasons.all():
            if str(season.season_number) in chosen:
                ensure_season(subject, season.season_number)
                # Never tick an episode that has not aired, even in a season ticked
                # whole: an episode still to come is not one the member has seen.
                # Left out of both lists rather than cleared, so a viewing already
                # on the books survives a date the broadcaster moved.
                watched.extend(season.episodes.exclude(air_date__gt=today))
            else:
                unwatched.extend(season.episodes.all())
        return watched, unwatched
    if isinstance(subject, TvSeason):
        ensure_season(subject.show, subject.season_number)
        chosen = set(request.POST.getlist("episode"))
        # A viewing already on the books keeps its box, aired or not. Without this,
        # a broadcaster pushing a date back would make the picker refuse an episode
        # the member had already logged — and refusing it here means dropping it in
        # the cleared pile, which would delete their viewing on the next save.
        logged = set(episode_logs(request.user, subject))
        watched, unwatched = [], []
        for episode in subject.episodes.all():
            # An episode still to come is not one anybody has seen, whichever
            # picker the box was ticked in. The show's list already refused them;
            # the season's took whatever was posted, so a box left checked from a
            # stale page could log a viewing of something not yet broadcast.
            pickable = has_aired(episode) or episode.id in logged
            (watched if pickable and str(episode.pk) in chosen else unwatched).append(episode)
        return watched, unwatched
    return [], []  # an episode is its own viewing; there is nothing under it to pick


def _mark_context(user, subject, state, watched, total):
    """The picker's form, its rows and any new-episode nudge, for a detail page.

    ``new_episodes`` is how a finished show that has aired more since is surfaced
    rather than silently reading as complete: episodes that came out after the day
    the member marked it watched and are still unticked. The shelf stays as the member
    left it — the nudge is the prompt, not an automatic downgrade.
    """
    # A season watched through the show carries no shelf of its own, so the show's
    # standing or a complete progress reads as watched too. A standing the member
    # set by hand (watching, dropped) is left to speak for itself.
    is_watched = claims_whole(user, subject) or (not state and bool(total) and watched >= total)
    held = logged_watch(subject, user) if user.is_authenticated else None
    return {
        "mark_form": TvMarkWatchedForm(
            initial=_mark_initial(user, subject, held, may_be_finished=is_watched),
            reader=user,
            logged=held is not None,
        )
        if user.is_authenticated
        else None,
        "mark_children": mark_children(user, subject),
        "is_watched": is_watched,
        "not_out": not has_aired(subject),
        "new_episodes": new_episodes_for(user, subject) if is_watched else 0,
    }


def mark_children(user, subject):
    """Return the rows the watched picker draws — seasons, episodes, or none."""
    if isinstance(subject, TvShow):
        return _season_children(user, subject)
    if isinstance(subject, TvSeason):
        return _episode_children(user, subject)
    return []


def _season_children(user, show):
    counts = watched_episode_counts(user, show)
    watched_anything = any(counts.values())
    today = timezone.localdate()
    rows = []
    for season in show.seasons.order_by("season_number"):
        total = max(season.episode_count, season.episodes.count())
        watched = counts.get(season.id, 0)
        is_special = season.season_number == 0
        # Checked when already fully watched, or — when first marked watched — every released
        # season but the specials. A season not out yet (no air date, or dated
        # ahead) or with no episodes is left for the member to pick, not swept in.
        fully_watched = total > 0 and watched >= total
        released = season.air_date is not None and season.air_date <= today
        first_mark = not watched_anything and not is_special and total > 0 and released
        rows.append(
            {
                "field": "season",
                "value": season.season_number,
                "label": _season_label(season),
                "is_special": is_special,
                "watched": watched,
                "total": total,
                "aired": has_aired(season),
                "checked": fully_watched or first_mark,
            }
        )
    return rows


def _episode_children(user, season):
    logs = episode_logs(user, season)
    watched_anything = bool(logs)
    rows = []
    for episode in season.episodes.order_by("episode_number"):
        seen = episode.id in logs
        # An episode still to air is never checked by default — it is not one the
        # member could have seen.
        aired = has_aired(episode)
        rows.append(
            {
                "field": "episode",
                "value": episode.pk,
                "label": _episode_label(episode),
                "watched": seen,
                # Already logged means already reachable, whatever the catalogue
                # now says the date is — see :func:`_picked_episodes`.
                "aired": aired or seen,
                "checked": seen or (not watched_anything and aired),
            }
        )
    return rows


def _mark_initial(user, subject, entry, *, may_be_finished=True):
    """Prefill the mark form from ``entry``, the member's viewing of the subject, if any.

    ``may_be_finished`` is false when the page has already counted that some
    episode is unseen, which spares it asking again season by season.
    """
    if entry is None:
        initial = {"visibility": default_for(user)}
        if may_be_finished and (finished := finished_on(user, subject)):
            initial["watched_date"], initial["watched_precision"] = finished
        return initial
    initial = {
        "watched_date": entry.watched_date,
        "watched_precision": entry.watched_precision,
        "review": entry.review,
        "spoiler": entry.spoiler,
        "visibility": entry.visibility,
    }
    if entry.rating is not None:
        half_star = min(max(round(entry.rating * 2) / 2, 0.5), 5.0)
        initial["rating"] = f"{half_star:.1f}"
    return initial


def _episode_label(episode):
    number = _("Episode %(number)s") % {"number": episode.episode_number}
    return f"{number} · {episode.display_name}" if episode.display_name else number


def _log_viewing(request, subject, entry):
    """Create or correct one log entry through the log form."""
    holder = grade_holder(watch_diary(subject, request.user))
    graded = holder if holder is not None and holder.pk != entry.pk else None
    if request.method == "POST":
        # Read before the form binds: validating it writes the new day onto the row.
        was = (
            (entry.watched_date, entry.watched_precision)
            if entry is not None and entry.pk
            else None
        )
        published_for = entry.visibility if entry is not None and entry.activity_id else None
        form = TvWatchForm(request.POST, instance=entry, reader=request.user, graded=graded)
        written = refused = None
        if form.is_valid():
            try:
                written = log_viewing(
                    request.user,
                    entry,
                    was=was,
                    announce=form.cleaned_data.get("announce", False),
                )
            except BeforeTheFirst as error:
                refused = error
                form.add_error("watched_date", before_the_first(error))
        if form.is_valid() and refused is None:
            if written is None:
                messages.info(request, NOTHING_CHANGED)
                return redirect(_subject_url(subject))
            messages.success(request, _("Your log has been saved."))
            if published_for not in (None, entry.visibility):
                messages.warning(request, POSTED_AGAIN)
            return redirect(_subject_url(subject))
        messages.error(request, _("Your log could not be saved, please check the form."))
    else:
        form = TvWatchForm(instance=entry, reader=request.user, graded=graded)
    return render(
        request,
        "tv/log_watch.html",
        {
            "form": form,
            "subject_label": _subject_label(subject),
            "trail": _subject_trail(subject),
            "back_url": _subject_url(subject),
        },
    )


# --- Helpers ----------------------------------------------------------------


def _get_subject(level, subject_id):
    model = _LEVELS.get(level)
    if model is None:
        raise Http404("Unknown subject level")
    return get_object_or_404(model, pk=subject_id)


def _get_container(level, subject_id):
    """Resolve a show or a season, refusing an episode outright.

    The two standings are about containers, and no interface offers either on an
    episode. A hand-made POST asking for one is answered with a 404 rather than
    the ``TypeError`` :func:`~tv.models.container_field` would raise deeper in.
    """
    if level == "episode":
        raise Http404("An episode holds no shelf of its own")
    return _get_subject(level, subject_id)


def _subject_url(subject):
    return subject.get_absolute_url()


def _back_from(request, subject):
    """Return to the page a tick was pressed on.

    An episode ticked in its season's list goes back to that list, at its own row:
    landing on the episode's page sent a member ticking a season's worth of them
    back and forth twenty times.
    """
    if request.POST.get("from") == "season" and isinstance(subject, TvEpisode):
        return redirect(f"{subject.season.get_absolute_url()}#episode-{subject.id}")
    return redirect(_subject_url(subject))


def _season_label(season):
    return season.label


def _subject_label(subject):
    if isinstance(subject, TvEpisode):
        season = subject.season
        return f"{season.show.display_title} · {_episode_code(subject)}"
    if isinstance(subject, TvSeason):
        return f"{subject.show.display_title} · {_season_label(subject)}"
    return subject.display_title


def _episode_code(episode):
    """The short form a breadcrumb wants, as against the picker's fuller label.

    Named apart because it used to be called ``_episode_label`` too, and being the
    later of the two definitions it won: every checkbox on a season's picker read
    "S2E42" where it meant to read the episode's title.

    The spelling itself is not this module's to choose: an episode is written one
    way on this site — see :func:`fedi.services.tv.episode_code` — and a page that
    spelled it its own way is how "S2E42" and "S02E42" came to name the same
    episode on two pages a click apart.
    """
    return episode_code(episode.season.season_number, episode.episode_number)


def _crumb(subject, label):
    return {"url": subject.get_absolute_url(), "label": label}


def _subject_trail(subject):
    """Every page a subject hangs from, itself last: what a form sits under.

    A page rendering the log form was handed one of a show, a season or an
    episode and cannot tell which from the template, so the chain is worked out
    here — the one place that already knows the three apart.
    """
    if isinstance(subject, TvEpisode):
        season = subject.season
        return [
            _crumb(season.show, season.show.display_title),
            _crumb(season, _season_label(season)),
            _crumb(subject, _episode_code(subject)),
        ]
    if isinstance(subject, TvSeason):
        return [
            _crumb(subject.show, subject.show.display_title),
            _crumb(subject, _season_label(subject)),
        ]
    return [_crumb(subject, subject.display_title)]


def _own_log(request, subject):
    return logged_watch(subject, request.user) if request.user.is_authenticated else None


def _circle(request, subject):
    """Return what the accounts the reader follows made of this subject.

    Read once and handed to the page whole, because the same answer decides
    three things: the card in the margin, the order the reviews are drawn in,
    and the order the peers' entries are drawn in.
    """
    circle = circle_on(subject, request.user)
    average, graders = circle_rating(circle)
    return {"circle": circle, "circle_average": average, "circle_graders": graders}


def _reviews(request, subject, circle):
    """Return what has been written about a subject, the reader's own leading it.

    Their review used to stand in a section above these called "Your viewings",
    which is neither what it is nor where it belongs: a review is a review, and
    the panel beside the list already says the day and the grade. What is theirs
    about it is what may be done with it, and that travels on the row.

    Behind their own come the accounts they follow, because a review by somebody
    whose taste the reader knows is the one they came for and it should not be
    somewhere down a list of strangers.
    """
    own = []
    if request.user.is_authenticated:
        own = [entry for entry in watch_diary(subject, request.user) if entry.review]
    written = list(
        subject_reviews(
            subject,
            viewer=request.user,
            exclude_user=request.user if request.user.is_authenticated else None,
        )
    )
    # The reactions on every post in the list, read in three queries rather than three
    # per row: a review is a post, and the rows offer what a post offers.
    strips = strips_for(
        [note_address(entry) for entry in own + written],
        acting_actor(request),
        reader=actor_of(request.user),
    )
    here, _away = followed_places(circle)
    spoiler = spoiler_on(request.user, subject)
    return [_review_row(entry, strips, own=True) for entry in own] + led_by(
        [{**_review_row(entry, strips), "spoiler": spoiler} for entry in written],
        here,
        lambda row: row["user"].username,
    )


def _review_row(entry, strips, own=False):
    """Shape a ``TvWatch`` as one row of a subject's reviews.

    Everybody's row is the same row. The reader's own carries what only they can
    do with it — correct it, take it back, open the post it published — which the
    template draws as the strip and the menu every post on this site carries.
    """
    profile = getattr(entry.user, "userprofile", None)
    row = {
        "id": entry.id,
        "user": entry.user,
        "avatar_url": getattr(profile, "avatar_url", "") or "",
        "watched_date": entry.watched_date,
        "watched_precision": entry.watched_precision,
        "rating": entry.rating,
        "review": entry.review,
        # The author's own word that it gives the episode away, which folds it
        # for everybody else whatever they have seen.
        "warning": _("Marked as a spoiler by its author") if entry.spoiler and not own else "",
        "says_spoiler": entry.spoiler and own,
        "own": own,
        **strips.get(note_address(entry), NO_STRIP),
    }
    if own:
        # Where a viewing came from is the member's own business and is said on
        # their row alone, as it was in the section this replaced.
        row["source"] = entry.get_source_display() if entry.source != SOURCE_MANUAL else ""
        row["label"] = _subject_label(entry.subject)
        row["asks"] = asks_before_retracting(entry)
        # Who may read it, which is a fact about the post and not about the
        # viewing: only the reader's own row says it, because only they are
        # deciding anything by it.
        row["visibility"] = shown_as(
            getattr(entry.activity, "visibility", ""),
            entry.activity.payload.get("object") if entry.activity else None,
            ours=True,
        )
    return row


def _review_slices(request, subject, level, circle):
    """Return the first screenful of each list of reviews, and where the rest lives.

    Both lists ran to whatever had ever been written about the subject. The page
    now shows a screenful of each and ends on the address of the page holding
    the whole of it.
    """
    reviews, reviews_next = opening_slice(
        _reviews(request, subject, circle),
        REVIEWS_PER_PAGE,
        reverse("tv_reviews", args=[level, subject.id]),
    )
    remote, remote_next = opening_slice(
        _remote_reviews(request, subject, circle),
        REVIEWS_PER_PAGE,
        reverse("tv_remote_reviews", args=[level, subject.id]),
    )
    return {
        "reviews": reviews,
        "reviews_next": reviews_next,
        "remote_reviews": remote,
        "remote_reviews_next": remote_next,
    }


def tv_review_page(request, level, subject_id, whose):
    """Every review of a subject, a screenful at a time.

    The subject's page draws the first screenful of each of its two lists and
    ends on a link here for the rest. A page and not a bare slice, so that
    somebody without script follows that link to something; and one list per
    address, because two paginated lists on one address cannot say which of them
    a request for more is about.
    """
    subject = _get_subject(level, subject_id)
    circle = circle_on(subject, request.user)
    mine = whose == "members"
    rows = _reviews(request, subject, circle) if mine else _remote_reviews(request, subject, circle)
    page_obj, next_page_url = page_of(request, rows, REVIEWS_PER_PAGE)
    return paged_render(
        request,
        "tv/subject_reviews.html",
        "tv/components/review_rows.html" if mine else "tv/components/remote_review_rows.html",
        {
            "subject": subject,
            "level": level,
            "label": _subject_label(subject),
            "trail": _subject_trail(subject),
            "whose": whose,
            "page_obj": page_obj,
            "next_page_url": next_page_url,
            "reviews": page_obj.object_list if mine else [],
            "remote_reviews": [] if mine else page_obj.object_list,
        },
    )


def _ratings_url(request, level, subject) -> str:
    """Where a page fetches its outside scores; a visitor's page asks nobody for them."""
    return reverse("tv_ratings", args=[level, subject.id]) if may_reach_out(request) else ""


def _ratings(subject) -> dict:
    """Return every rating figure a subject's page shows, gathered once.

    The two populations are read apart — members here, accounts elsewhere — and
    handed to the card both apart and put together, which is the one place that
    knows how many people stand behind each and so how to weigh them.
    """
    here = member_rating(subject)
    elsewhere = remote_rating(subject)
    return {
        "rating_shown": here[0],
        "rating_graders": here[1],
        "fedi_rating_average": elsewhere[0],
        "fedi_rating_count": elsewhere[1],
        "rating_scopes": rating_scopes(here, elsewhere),
    }


def _remote_reviews(request, subject, circle):
    """Return the entries peers published about ``subject`` as rows to draw.

    Two addresses each, as every peer's post on this site has: the page this
    server draws it on, where a reply or a like of ours would hang from, and the
    original, which is where the conversation around it actually is. Both are
    read for the whole section at once — one query for the pages and one for the
    counts, rather than two per row.

    Led, as the members' reviews are, by the accounts the reader follows.
    """
    reviews = list(remote_reviews(subject, viewer=request.user))
    strips = strips_for(
        (review.ap_id for review in reviews), acting_actor(request), reader=actor_of(request.user)
    )
    spoiler = spoiler_on(request.user, subject)
    rows = []
    for review in reviews:
        actor = review.remote_actor
        host, username = actor.host, actor.username
        profile_url = (
            (remote_profile_url(host, username) if host and username else "")
            or peer_link(actor.profile_url)
            or peer_link(actor.id)
        )
        rows.append(
            {
                # The IRI as well as the handle: a page that leads with the
                # accounts the reader follows has to recognise one, and a handle
                # is only unique on the server that issued it.
                "actor_id": actor.id,
                "display_name": actor.display_name or username,
                "handle": f"@{username}@{host}" if host else f"@{username}",
                "avatar_url": peer_link(actor.avatar_url),
                "profile_url": profile_url,
                "origin_url": peer_link(review.url) or peer_link(review.ap_id),
                "rating": review.rating,
                "review": review.review,
                "warning": review.warning,
                "date": review.published,
                "state": WIRE_STATE_DISPLAY.get(review.watch_state, ""),
                "spoiler": spoiler,
                **strips.get(review.ap_id, NO_STRIP),
            }
        )
    _here, away = followed_places(circle)
    return led_by(rows, away, lambda row: row["actor_id"])
