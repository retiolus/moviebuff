from django.conf import settings
from django.contrib import messages
from django.contrib.auth.decorators import login_required
from django.http import Http404, HttpResponse, JsonResponse
from django.shortcuts import get_object_or_404, redirect, render
from django.urls import reverse
from django.utils import formats, timezone
from django.utils.translation import gettext as _
from django.views.decorators.http import require_POST

from fedi.audience import shown_as
from fedi.circle import circle_on, circle_rating, followed_places, led_by
from fedi.selectors import NO_STRIP, note_address, strips_for
from fedi.services.movies import movie_ap_object
from fedi.utils import absolute_url, wants_activitypub
from fedi.utils_actor import actor_of
from fedi.utils_remote import peer_link, remote_profile_url
from fedi.views import acting_actor
from moviebuff.facts import movie_facts
from moviebuff.pagination import REVIEWS_PER_PAGE, opening_slice, page_of, paged_render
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
    has_come_out,
    logged_entry,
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


def movie_details(request, movie_id):
    movie = get_object_or_404(Movie, id=movie_id)

    # ActivityPub §3.2: the same address answers with the movie itself when a
    # peer asks for it that way. Served from what is already known — a peer
    # dereferencing an identifier must not set off a call to TMDB.
    if settings.ACTIVITYPUB_ENABLED and wants_activitypub(request):
        response = JsonResponse(movie_ap_object(movie), content_type="application/activity+json")
        response["Vary"] = "Accept"
        return response

    # A HEAD only asks whether the address stands: NeoDB sends one before it reads
    # a title it was handed, as many times as a list holds titles. Answered from
    # the row, so it sets off no TMDB refresh.
    if request.method == "HEAD":
        response = HttpResponse()
        response["Vary"] = "Accept"
        return response

    reaches_out = may_reach_out(request)
    if reaches_out:
        refresh_movie(movie)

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
        # What the reader wrote is a review like any other and goes in with them,
        # at the head. It had a list of its own above the reviews, which said a
        # second time what the panel beside it says — the day, the grade — and
        # called a review a viewing. What is actually theirs about it is the
        # handful of things they can do with it, and those travel on the row.
        own_written = [entry for entry in diary if entry.review]
        history = movie_history(movie, request.user)

    # Who among the people the reader follows has touched this film. The block
    # in the margin says where each of them stands; here it also decides an
    # order, because a review by somebody whose taste the reader knows is the
    # one they came to read and it should not be somewhere down a list of
    # strangers.
    circle = circle_on(movie, request.user)
    circle_average, circle_graders = circle_rating(circle)
    members, peers = _review_lists(request, movie, circle, own=own_written)
    # A screenful of each, and the address of the page holding the rest. The
    # lists had no end at all: every review ever written about a film was on it.
    reviews, reviews_next = opening_slice(
        members, REVIEWS_PER_PAGE, reverse("movie_reviews", args=[movie.id])
    )
    fedi_reviews, fedi_reviews_next = opening_slice(
        peers, REVIEWS_PER_PAGE, reverse("movie_remote_reviews", args=[movie.id])
    )

    average, rating_count = member_rating(movie)
    fedi_average, fedi_rating_count = federated_rating(movie)
    scopes = rating_scopes((average, rating_count), (fedi_average, fedi_rating_count))

    # This address is also the movie's identity in the Fediverse, and it answers
    # a peer with the movie itself. Two representations, so anything caching it
    # is told which one it holds.
    response = render(
        request,
        "movies/movie_details.html",
        {
            "movie": movie,
            "canonical_url": absolute_url(movie.get_absolute_url()),
            "in_watchlist": in_watchlist,
            "watchlist_asks": watchlist_asks,
            "diary": diary,
            "not_out": request.user.is_authenticated and not has_come_out(movie),
            "history": history,
            "last_watched": diary[0] if diary else None,
            "watched_today": any(
                entry.watched_precision == Precision.DAY
                and timezone.localdate(entry.watched_date) == timezone.localdate()
                for entry in diary
            ),
            # The card offers to take a lone viewing back; several come off one
            # at a time from the history.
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

    Read the same way by the film's page and by the pages holding the whole of
    either list, so that "show more" continues the list it was next to rather
    than a differently ordered one.

    ``own`` is the reader's own reviewed viewings, which lead the first list
    whether or not they follow anybody. Every post either list holds gets its
    strip here, in the three queries the whole page costs rather than three per
    row: a review is a post, and the rows offer what a post offers.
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
    members = [_review_row(entry, strips, own=True) for entry in own] + led_by(
        [_review_row(entry, strips) for entry in written],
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

    The film's page draws the first screenful of each of its two lists and ends
    on a link here for the rest. A page and not a bare slice, for two reasons:
    somebody without script has to be able to follow that link to something, and
    "all the reviews of this film" is worth being an address of its own.

    One list per address rather than both on one. Two paginated lists on a
    single address cannot say which of them a request for more is about.
    """
    movie = get_object_or_404(Movie, id=movie_id)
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

    The page renders without waiting on Rotten Tomatoes or IMDb; HTMX asks this
    for the badges once the page is up, and a reader without script keeps the
    TMDB score the page already showed.
    """
    movie = get_object_or_404(Movie, id=movie_id)
    badges = movie_ratings_fetch(
        movie, client_ip=client_address(request), reach_out=may_reach_out(request)
    )
    return render(
        request,
        "moviebuff/components/rating_badges.html",
        {"rating_badges": badges, "ratings_warm": True},
    )


def _review_row(entry, strips, own=False):
    """Shape a ``Watched`` entry as one row of the movie's reviews.

    Everybody's row is the same row, and every row is a post: it carries the
    strip a post carries in a feed — a like, an answer, a boost — and the menu
    beside it. What the reader's own adds is what only they may do with it,
    which is correcting it and taking it back.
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
        # The author's own word that it gives the film away, which folds it for
        # everybody else.
        "warning": _("Marked as a spoiler by its author") if entry.spoiler and not own else "",
        "says_spoiler": entry.spoiler and own,
        "own": own,
        **strips.get(note_address(entry), NO_STRIP),
    }
    if own:
        # A viewing old enough to have been read is taken back on a page that
        # asks what becomes of its post; a slip of the last hour goes in one
        # press. See :func:`moviebuff.shelf_rows.asks_before_retracting`.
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


def _remote_review_rows(entries, strips):
    """Shape the reviews peers published about a movie as rows to draw.

    Two addresses each, as every peer's post on this site has: the page this
    server draws it on, where a reply or a like of ours hangs from, and the
    original, which is where the conversation around it actually is.
    """
    return [
        {
            # The IRI as well as the handle: a page that leads with the accounts
            # the reader follows has to recognise one, and a handle is only
            # unique on the server that issued it.
            "actor_id": entry.remote_actor.id,
            "handle": f"@{entry.remote_actor.username}@{entry.remote_actor.host}",
            "display_name": entry.remote_actor.display_name or entry.remote_actor.username,
            "avatar_url": peer_link(entry.remote_actor.avatar_url),
            "profile_url": remote_profile_url(entry.remote_actor.host, entry.remote_actor.username),
            "rating": entry.rating,
            "review": entry.review,
            "warning": entry.warning,
            # A peer only tells us when it was watched if it says so; the date the
            # note was published stands in, rather than showing nothing.
            "date": entry.watched_date or entry.published,
            "origin_url": peer_link(entry.url) or peer_link(entry.ap_id),
            **strips.get(entry.ap_id, NO_STRIP),
        }
        for entry in entries
    ]


@login_required
@require_POST
def add_watchlist(request, movie_id):
    movie = get_object_or_404(Movie, id=movie_id)
    shelve_movie(request.user, movie)
    return redirect("movie_details", movie_id=movie_id)


@login_required
@require_POST
def remove_watchlist(request, movie_id):
    """Take a film off the watchlist, asking first about an old post."""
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
    """The page asking whether an old watchlist line's post goes with it."""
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
    """Render the keep-or-delete page for a film."""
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
    """Log a movie today, first seen or seen again."""
    movie = get_object_or_404(Movie, id=movie_id)
    try:
        if watch_today(request.user, movie) is None:
            messages.info(request, NOTHING_CHANGED)
    except NotOutYet:
        messages.error(request, _("This is not out yet."))
    return redirect("movie_details", movie_id=movie_id)


@login_required
def watch_again(request, movie_id):
    """Log a rewatch of a film on another day."""
    movie = get_object_or_404(Movie, id=movie_id)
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
                watched_precision=form.cleaned_data["watched_precision"],
                rating=None,
                review="",
                spoiler=False,
                visibility=form.cleaned_data["visibility"] or default_for(request.user),
                announce=form.cleaned_data.get("announce", False),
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
    """Take one viewing out of the diary, asking first about an old post."""
    entry = get_object_or_404(Watched, id=entry_id, user=request.user)
    forget = retract_answer(request, asks_before_retracting(entry))
    if forget is None:
        return ask_first(request, reverse("retract_watched", args=[entry.id]))
    remove_viewing(entry, forget=forget)
    tell_retracted(request, forget)
    return redirect("movie_details", movie_id=entry.movie_id)


@login_required
def retract_watched(request, entry_id):
    """The page asking whether an old viewing's post goes with it."""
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

    A member gets one log per movie: logging a movie they already logged reopens
    that entry rather than adding a second one.
    """
    movie = get_object_or_404(Movie, id=movie_id)
    entry = logged_entry(movie, request.user) or Watched(movie=movie, user=request.user)
    return _log_viewing(request, entry)


@login_required
def edit_watched(request, entry_id):
    """Correct a viewing already in the member's diary."""
    entry = get_object_or_404(Watched, id=entry_id, user=request.user)
    return _log_viewing(request, entry)


def _log_viewing(request, entry):
    """Create or correct one diary entry through the log form."""
    if entry.pk is None and not has_come_out(entry.movie):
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
                    watched_precision=form.cleaned_data["watched_precision"],
                    rating=form.cleaned_data["rating"],
                    review=form.cleaned_data["review"],
                    spoiler=form.cleaned_data["spoiler"],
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
        {"form": form, "movie": entry.movie, "entry": entry},
    )


def handle_tmdb_redirect(request, tmdb_id):
    """Take a TMDB movie id to its local page, cataloguing the film the first time.

    The id is the client's to choose, so cataloguing one this server has never
    held is an outbound call a client can set off by counting: a visitor is asked
    to sign in first, and a member spends from the budget a search spends. A film
    already here is found without leaving the building and costs nothing, which
    is what keeps a reader opening the same page twice out of a bound meant for
    a sweep.
    """
    movie = resolve_movie(PROVIDER_TMDB, tmdb_id)
    if movie is None:
        if not may_reach_out(request):
            return redirect(log_in_first(request.get_full_path()))
        if response := out_of_budget(request):
            return response
        movie = catalogue_movie(tmdb_id)
    if movie is None:
        # A film out of reach is a page that cannot be shown, not a crash — the
        # same answer a show's own redirect gives.
        raise Http404(_("That movie could not be found."))
    return redirect("movie_details", movie_id=movie.id)
