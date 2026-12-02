from django.conf import settings
from django.contrib import messages
from django.contrib.auth.decorators import login_required
from django.http import Http404, HttpResponse, JsonResponse
from django.shortcuts import get_object_or_404, redirect, render
from django.urls import reverse
from django.utils import formats, timezone
from django.utils.translation import gettext as _
from django.views.decorators.http import require_POST

from fedi.circle import circle_on, circle_rating, followed_places, led_by
from fedi.selectors import NO_STRIP, names_in_peer_entries, note_address, strips_for
from fedi.services.movies import movie_ap_object
from fedi.serving import shared
from fedi.utils import absolute_url, wants_activitypub
from fedi.utils_actor import actor_of
from fedi.utils_remote import peer_link, remote_profile_url
from fedi.views import acting_actor
from moviebuff.facts import movie_facts
from moviebuff.pagination import REVIEWS_PER_PAGE, opening_slice, page_of, paged_render
from moviebuff.rating_scopes import rating_scopes
from moviebuff.reviews import review_row
from moviebuff.search import out_of_budget
from moviebuff.sensitive_titles import hidden_title, title_kept_from, warning_for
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
    BeforeTheFirst,
    NotOutYet,
    before_the_first,
    grade_holder,
)
from moviebuff.visibility import WatchAgainForm, default_for

from .entries import (
    log_viewing,
    remove_viewing,
    shelve_movie,
    unshelve_movie,
    watch_today,
)
from .forms import WatchedForm
from .models import PROVIDER_TMDB, Movie, Watched, Watchlist
from .selectors import (
    federated_rating,
    federated_reviews,
    logged_entry,
    may_be_logged,
    member_rating,
    movie_diary,
    movie_history,
    movie_reviews,
    resolve_movie,
)
from .services import (
    catalogue_movie,
    movie_more_at,
    movie_rating_strip,
    movie_ratings_fetch,
    movie_where_to_watch,
    refresh_movie,
)


def _shown_movie(request, movie_id) -> Movie:
    """The film at ``movie_id``, 404 for a reader it is hidden from."""
    movie = get_object_or_404(Movie, id=movie_id)
    if title_kept_from(request.user, movie):
        raise Http404
    return movie


def movie_details(request, movie_id):
    movie = get_object_or_404(Movie, id=movie_id)

    # ActivityPub §3.2: the same address answers a peer with the movie itself, from what is known:
    # dereferencing must not set off a call to TMDB.
    if settings.ACTIVITYPUB_ENABLED and wants_activitypub(request):
        response = shared(
            JsonResponse(movie_ap_object(movie), content_type="application/activity+json")
        )
        response["Vary"] = "Accept"
        return response

    # NeoDB sends a HEAD before reading a title it was handed, once per title in a list: answered
    # from the row, no TMDB refresh.
    if request.method == "HEAD":
        response = HttpResponse()
        response["Vary"] = "Accept"
        return response

    reaches_out = may_reach_out(request)
    if reaches_out:
        refresh_movie(movie)
    # After the refresh: a title read for the first time may only now say what it is.
    if title_kept_from(request.user, movie):
        return hidden_title(request, movie)

    in_watchlist = False
    watchlist_asks = False
    diary = []
    own_written = []
    history = []
    last_rating = None
    own_log = None
    if request.user.is_authenticated:
        watchlist_entry = Watchlist.objects.live().filter(user=request.user, movie=movie).first()
        in_watchlist = watchlist_entry is not None
        watchlist_asks = asks_before_retracting(watchlist_entry)
        own_log = logged_entry(movie, request.user)
        diary = list(movie_diary(movie, request.user))
        # A rewatch logged without a rating does not undo the last one given.
        last_rating = next((entry.rating for entry in diary if entry.rating is not None), None)
        # The reader's own text is a review like any other and goes in with them, at the head.
        own_written = [entry for entry in diary if entry.review]
        history = movie_history(movie, request.user)

    # Who among the people the reader follows has touched this film: also decides the order, so a
    # known taste leads.
    circle = circle_on(movie, request.user)
    circle_average, circle_graders = circle_rating(circle)
    members, peers = _review_lists(request, movie, circle, own=own_written)
    reviews, reviews_next = opening_slice(
        members, REVIEWS_PER_PAGE, reverse("movie_reviews", args=[movie.id])
    )
    fedi_reviews, fedi_reviews_next = opening_slice(
        peers, REVIEWS_PER_PAGE, reverse("movie_remote_reviews", args=[movie.id])
    )

    average, rating_count = member_rating(movie)
    fedi_average, fedi_rating_count = federated_rating(movie)
    scopes = rating_scopes((average, rating_count), (fedi_average, fedi_rating_count))

    # This address is also the movie's identity in the Fediverse: two representations, so caches are
    # told which.
    response = render(
        request,
        "movies/movie_details.html",
        {
            "movie": movie,
            "poster_warning": warning_for(request.user, movie),
            "canonical_url": absolute_url(movie.get_absolute_url()),
            "in_watchlist": in_watchlist,
            "watchlist_asks": watchlist_asks,
            "diary": diary,
            "not_out": request.user.is_authenticated and not may_be_logged(movie),
            "history": history,
            "last_watched": diary[0] if diary else None,
            "watched_today": any(
                entry.watched_precision == Precision.DAY
                and entry.watched_day == timezone.localdate()
                for entry in diary
            ),
            # The card offers to take a lone viewing back; several come off one at a time.
            "watched_asks": len(diary) == 1 and asks_before_retracting(diary[0]),
            "last_rating": last_rating,
            "form": (
                WatchedForm(
                    instance=own_log or Watched(user=request.user, movie=movie),
                    reader=request.user,
                )
                if request.user.is_authenticated
                else None
            ),
            "reviews": reviews,
            "reviews_next": reviews_next,
            "circle": circle,
            "circle_average": circle_average,
            "circle_graders": circle_graders,
            "member_rating_average": average,
            "member_rating_count": rating_count,
            "rating_scopes": scopes,
            "fedi_reviews": fedi_reviews,
            "fedi_reviews_next": fedi_reviews_next,
            "fedi_rating_average": fedi_average,
            "fedi_rating_count": fedi_rating_count,
            # A visitor's page asks nobody for its outside scores.
            "ratings_url": reverse("movie_ratings", args=[movie.id]) if reaches_out else "",
            "more_at": movie_more_at(movie),
            "where_to_watch": movie_where_to_watch(movie, request.user),
            "facts": movie_facts(movie),
            **movie_rating_strip(movie),
        },
    )
    response["Vary"] = "Accept"
    return response


def _review_lists(request, movie, circle, *, own=()):
    """Return the film's two lists of reviews, each led by the accounts followed.

    Shared with the pages holding whole lists: "show more" continues the same order.
    """
    here, away = followed_places(circle)
    written = list(
        movie_reviews(
            movie,
            exclude_user=request.user if request.user.is_authenticated else None,
            viewer=request.user,
        )
    )
    from_peers = list(federated_reviews(movie, viewer=request.user))
    strips = strips_for(
        [note_address(entry) for entry in list(own) + written]
        + [entry.ap_id for entry in from_peers],
        acting_actor(request),
        reader=actor_of(request.user),
    )
    members = [review_row(entry, strips, own=True) for entry in own] + led_by(
        [review_row(entry, strips) for entry in written],
        here,
        lambda row: row["user"].username,
    )
    peers = led_by(
        _remote_review_rows(from_peers, strips),
        away,
        lambda row: row["actor_id"],
    )
    return members, peers


def movie_review_page(request, movie_id, whose):
    """Every review of a film, a screenful at a time.

    A page, not a slice: reachable without script. One list per address, so "more" is unambiguous.
    """
    movie = _shown_movie(request, movie_id)
    own = []
    if request.user.is_authenticated:
        own = [entry for entry in movie_diary(movie, request.user) if entry.review]
    members, peers = _review_lists(request, movie, circle_on(movie, request.user), own=own)
    mine = whose == "members"
    page_obj, next_page_url = page_of(request, members if mine else peers, REVIEWS_PER_PAGE)
    return paged_render(
        request,
        "movies/movie_reviews.html",
        "movies/components/review_rows.html"
        if mine
        else "movies/components/remote_review_rows.html",
        {
            "movie": movie,
            "whose": whose,
            "page_obj": page_obj,
            "next_page_url": next_page_url,
            "reviews": page_obj.object_list if mine else [],
            "fedi_reviews": [] if mine else page_obj.object_list,
        },
    )


def movie_ratings(request, movie_id):
    """Fetch and cache a movie's external badges, returning just the strip.

    HTMX asks for it once the page is up; a reader without script keeps the TMDB score.
    """
    movie = _shown_movie(request, movie_id)
    badges = movie_ratings_fetch(
        movie, client_ip=client_address(request), reach_out=may_reach_out(request)
    )
    return render(
        request,
        "moviebuff/components/rating_badges.html",
        {"rating_badges": badges, "ratings_warm": True},
    )


def _remote_review_rows(entries, strips):
    """Shape the reviews peers published about a movie as rows to draw.

    Two addresses each: this server's page (replies, likes hang here) and the original.
    """
    named = names_in_peer_entries(entries)
    return [
        {
            # The IRI as well as the handle: a handle is only unique on its own server.
            "actor_id": entry.remote_actor.id,
            "handle": f"@{entry.remote_actor.username}@{entry.remote_actor.host}",
            "display_name": entry.remote_actor.display_name or entry.remote_actor.username,
            "avatar_url": peer_link(entry.remote_actor.avatar_url),
            "profile_url": remote_profile_url(entry.remote_actor.host, entry.remote_actor.username),
            "rating": entry.rating,
            "review": entry.review,
            "mentioned": named.get(entry.ap_id, frozenset()),
            "warning": entry.warning,
            # A peer says when it was watched only if it chooses to: the publication date stands in.
            "date": entry.watched_date or entry.published,
            "origin_url": peer_link(entry.url) or peer_link(entry.ap_id),
            **strips.get(entry.ap_id, NO_STRIP),
        }
        for entry in entries
    ]


@login_required
@require_POST
def add_watchlist(request, movie_id):
    movie = _shown_movie(request, movie_id)
    shelve_movie(request.user, movie)
    return redirect("movie_details", movie_id=movie_id)


@login_required
@require_POST
def remove_watchlist(request, movie_id):
    movie = get_object_or_404(Movie, id=movie_id)
    entry = Watchlist.objects.live().filter(user=request.user, movie=movie).first()
    forget = retract_answer(request, asks_before_retracting(entry))
    if forget is None:
        return ask_first(request, reverse("retract_watchlist", args=[movie.id]))
    unshelve_movie(request.user, movie, forget=forget)
    tell_retracted(request, forget)
    return redirect("movie_details", movie_id=movie_id)


@login_required
def retract_watchlist(request, movie_id):
    if request.method == "POST":
        return remove_watchlist(request, movie_id)
    movie = get_object_or_404(Movie, id=movie_id)
    entry = Watchlist.objects.live().filter(user=request.user, movie=movie).first()
    if not asks_before_retracting(entry):
        raise Http404("Nothing here needs confirming")
    return _retract_page(
        request,
        entry,
        action=reverse("retract_watchlist", args=[movie.id]),
        question=_("Take %(label)s off your watchlist?") % {"label": movie.display_title},
        title=_("Take it off your watchlist"),
        movie=movie,
    )


def _retract_page(request, entry, *, action, question, title, movie):
    page = reverse("movie_details", args=[movie.id])
    posted = timezone.localtime(stated_at(entry))
    return render(
        request,
        "moviebuff/retract_confirm.html",
        {
            "action": action,
            "stylesheet": "movies/movie_details.css",
            "title": title,
            "question": question,
            "published_on": formats.date_format(posted, "DATE_FORMAT"),
            "back_url": page,
            "trail": [{"url": page, "label": movie.display_title}],
        },
    )


@login_required
@require_POST
def add_watched(request, movie_id):
    movie = _shown_movie(request, movie_id)
    try:
        if watch_today(request.user, movie) is None:
            messages.info(request, NOTHING_CHANGED)
    except NotOutYet:
        messages.error(request, _("This is not out yet."))
    return redirect("movie_details", movie_id=movie_id)


@login_required
def watch_again(request, movie_id):
    movie = _shown_movie(request, movie_id)
    if not Watched.objects.filter(user=request.user, movie=movie).exists():
        return redirect("add_to_watched", movie_id=movie.id)
    form = WatchAgainForm(
        request.POST or None,
        initial={"visibility": default_for(request.user)},
        reader=request.user,
    )
    if request.method == "POST" and form.is_valid():
        try:
            written = log_viewing(
                request.user,
                Watched(user=request.user, movie=movie),
                watched_date=form.cleaned_data["watched_date"],
                watched_zone=form.cleaned_data["watched_zone"],
                watched_precision=form.cleaned_data["watched_precision"],
                rating=None,
                review="",
                spoiler=False,
                visibility=form.cleaned_data["visibility"] or default_for(request.user),
                announce=form.cleaned_data.get("announce", False),
                rewatch=True,
            )
        except BeforeTheFirst as refused:
            form.add_error("watched_date", before_the_first(refused))
        else:
            if written is None:
                messages.info(request, NOTHING_CHANGED)
            else:
                messages.success(request, _("Your log has been saved."))
            return redirect("movie_details", movie_id=movie.id)
    page = reverse("movie_details", args=[movie.id])
    return render(
        request,
        "moviebuff/watch_again.html",
        {
            "form": form,
            "action": reverse("watch_again", args=[movie.id]),
            "stylesheet": "movies/movie_details.css",
            "subject_label": movie.display_title,
            "trail": [{"url": page, "label": movie.display_title}],
        },
    )


@login_required
@require_POST
def remove_watched(request, entry_id):
    entry = get_object_or_404(Watched, id=entry_id, user=request.user)
    forget = retract_answer(request, asks_before_retracting(entry))
    if forget is None:
        return ask_first(request, reverse("retract_watched", args=[entry.id]))
    remove_viewing(entry, forget=forget)
    tell_retracted(request, forget)
    return redirect("movie_details", movie_id=entry.movie_id)


@login_required
def retract_watched(request, entry_id):
    gone = Watched.all_viewings.filter(id=entry_id, user=request.user, removed_at__isnull=False)
    if request.method == "POST" and gone.exists():
        return redirect("movie_details", movie_id=gone.get().movie_id)
    entry = get_object_or_404(Watched, id=entry_id, user=request.user)
    if request.method == "POST":
        return remove_watched(request, entry_id)
    if not asks_before_retracting(entry):
        raise Http404("Nothing here needs confirming")
    return _retract_page(
        request,
        entry,
        action=reverse("retract_watched", args=[entry.id]),
        question=_("Take %(label)s out of your viewings?") % {"label": entry.movie.display_title},
        title=_("Remove from watched"),
        movie=entry.movie,
    )


@login_required
def add_to_watched(request, movie_id):
    """Log a movie, with an optional rating and an optional review.

    One log per movie: logging one already logged reopens that entry.
    """
    movie = _shown_movie(request, movie_id)
    entry = logged_entry(movie, request.user) or Watched(movie=movie, user=request.user)
    return _log_viewing(request, entry)


@login_required
def edit_watched(request, entry_id):
    entry = get_object_or_404(Watched, id=entry_id, user=request.user)
    return _log_viewing(request, entry)


def _log_viewing(request, entry):
    if entry.pk is None and not may_be_logged(entry.movie):
        messages.error(request, _("This is not out yet."))
        return redirect("movie_details", movie_id=entry.movie_id)
    holder = grade_holder(movie_diary(entry.movie, request.user))
    graded = holder if holder is not None and holder.pk != entry.pk else None
    if request.method == "POST":
        # Read before the form binds: validating it writes the new answers onto the row.
        published_for = entry.visibility if entry.activity_id else None
        form = WatchedForm(request.POST, instance=entry, reader=request.user, graded=graded)
        written = refused = None
        if form.is_valid():
            try:
                written = log_viewing(
                    request.user,
                    entry,
                    watched_date=form.cleaned_data["watched_date"],
                    watched_zone=form.cleaned_data["watched_zone"],
                    watched_precision=form.cleaned_data["watched_precision"],
                    rating=form.cleaned_data["rating"],
                    review=form.cleaned_data["review"],
                    spoiler=form.cleaned_data["spoiler"],
                    language=form.cleaned_data["language"],
                    visibility=form.cleaned_data["visibility"],
                    announce=form.cleaned_data.get("announce", False),
                )
            except BeforeTheFirst as error:
                refused = error
                form.add_error("watched_date", before_the_first(error))
        if form.is_valid() and refused is None:
            if written is None:
                messages.info(request, NOTHING_CHANGED)
                return redirect("movie_details", movie_id=entry.movie_id)
            messages.success(request, _("Your log has been saved."))
            if published_for not in (None, entry.visibility):
                messages.warning(request, POSTED_AGAIN)
            return redirect("movie_details", movie_id=entry.movie_id)
        messages.error(request, _("Your log could not be saved, please check the form."))
    else:
        form = WatchedForm(instance=entry, reader=request.user, graded=graded)

    return render(
        request,
        "movies/add_to_watched.html",
        {
            "form": form,
            "movie": entry.movie,
            "entry": entry,
            "poster_warning": warning_for(request.user, entry.movie),
        },
    )


def handle_tmdb_redirect(request, tmdb_id):
    """Take a TMDB movie id to its local page, cataloguing the film the first time.

    The client picks the id: an unknown one is an outbound call: sign in first, budget spent.
    """
    movie = resolve_movie(PROVIDER_TMDB, tmdb_id)
    if movie is None:
        if not may_reach_out(request):
            return redirect(log_in_first(request.get_full_path()))
        if response := out_of_budget(request):
            return response
        movie = catalogue_movie(tmdb_id)
    if movie is None:
        # A film out of reach is a page that cannot be shown, not a crash.
        raise Http404(_("That movie could not be found."))
    return redirect("movie_details", movie_id=movie.id)
