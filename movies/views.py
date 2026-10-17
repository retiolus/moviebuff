from django.conf import settings
from django.contrib import messages
from django.contrib.auth.decorators import login_required
from django.http import Http404, JsonResponse
from django.shortcuts import get_object_or_404, redirect, render
from django.urls import reverse
from django.utils import formats, timezone
from django.utils.translation import gettext as _
from django.views.decorators.http import require_POST

from fedi.circle import circle_on, circle_rating, followed_places, led_by
from fedi.selectors import NO_MARKS, marks_for, note_address
from fedi.services.movies import movie_ap_object
from fedi.utils import wants_activitypub
from fedi.views import acting_actor
from moviebuff.facts import movie_facts
from moviebuff.pagination import REVIEWS_PER_PAGE, opening_slice, page_of, paged_render
from moviebuff.rating_scopes import rating_scopes
from moviebuff.search import out_of_budget
from moviebuff.shelf_rows import asks_before_retracting, retract, stated_at
from moviebuff.throttle import client_address

from .forms import WatchedForm, WatchlistForm
from .models import PROVIDER_TMDB, CustomWatchlist, CustomWatchlistItem, Movie, Watched, Watchlist
from .selectors import (
    federated_rating,
    federated_reviews,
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
    refresh_movie,
    shelve_movie,
    unshelve_movie,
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

    refresh_movie(movie)

    in_watchlist = False
    watchlist_asks = False
    on_lists = []
    diary = []
    own_written = []
    history = []
    last_rating = None
    own_log = None
    if request.user.is_authenticated:
        watchlist_entry = Watchlist.objects.live().filter(user=request.user, movie=movie).first()
        in_watchlist = watchlist_entry is not None
        watchlist_asks = asks_before_retracting(watchlist_entry)
        # Which of the reader's own lists already hold this movie. Naming them
        # here is what makes a list a place a movie can be taken off again: the
        # only page that could say so never asked.
        on_lists = CustomWatchlist.objects.filter(users=request.user, items__movie=movie).distinct()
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
            "in_watchlist": in_watchlist,
            "watchlist_asks": watchlist_asks,
            "on_lists": on_lists,
            "diary": diary,
            "history": history,
            "last_watched": diary[0] if diary else None,
            # The card offers to take a lone viewing back; several come off one
            # at a time from the history.
            "watched_asks": len(diary) == 1 and asks_before_retracting(diary[0]),
            "last_rating": last_rating,
            "form": WatchedForm(instance=own_log) if request.user.is_authenticated else None,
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
            "ratings_url": reverse("movie_ratings", args=[movie.id]),
            "more_at": movie_more_at(movie, request.user),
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
    whether or not they follow anybody. Every post either list holds is marked
    here, in the three queries the whole page costs rather than three per row:
    a review is a post, and the rows offer what a post offers.
    """
    here, away = followed_places(circle)
    written = list(
        movie_reviews(movie, exclude_user=request.user if request.user.is_authenticated else None)
    )
    from_peers = list(federated_reviews(movie))
    marks = marks_for(
        [note_address(entry) for entry in list(own) + written]
        + [entry.ap_id for entry in from_peers],
        acting_actor(request),
    )
    members = [_review_row(entry, marks, own=True) for entry in own] + led_by(
        [_review_row(entry, marks) for entry in written],
        here,
        lambda row: row["user"].username,
    )
    peers = led_by(
        _remote_review_rows(from_peers, marks),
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
    badges = movie_ratings_fetch(movie, client_ip=client_address(request))
    return render(
        request,
        "moviebuff/components/rating_badges.html",
        {"rating_badges": badges, "ratings_warm": True},
    )


def _review_row(entry, marks, own=False):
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
        "rating": entry.rating,
        "review": entry.review,
        "own": own,
        **marks.get(note_address(entry), NO_MARKS),
    }
    if own:
        # A viewing old enough to have been read is taken back on a page that
        # asks what becomes of its post; a slip of the last hour goes in one
        # press. See :func:`moviebuff.shelf_rows.asks_before_retracting`.
        row["asks"] = asks_before_retracting(entry)
        # Who may read it, which is a fact about the post and not about the
        # viewing: only the reader's own row says it, because only they are
        # deciding anything by it.
        row["visibility"] = getattr(entry.activity, "visibility", "")
    return row


def _remote_review_rows(entries, marks):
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
            "avatar_url": entry.remote_actor.avatar_url,
            "profile_url": reverse(
                "remote_profile", args=[entry.remote_actor.host, entry.remote_actor.username]
            ),
            "rating": entry.rating,
            "review": entry.review,
            # A peer only tells us when it was watched if it says so; the date the
            # note was published stands in, rather than showing nothing.
            "date": entry.watched_date or entry.published,
            "origin_url": entry.url or entry.ap_id,
            **marks.get(entry.ap_id, NO_MARKS),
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
    unshelve_movie(request.user, get_object_or_404(Movie, id=movie_id))
    return redirect("movie_details", movie_id=movie_id)


@login_required
def retract_watchlist(request, movie_id):
    """Ask what becomes of the post before an old list entry comes off.

    The film comes off either way — that is what the member pressed. The only
    answer this collects is whether the note it published months ago goes with
    it. A slip of the last hour never gets here: it comes off in one press and
    takes its post with it. The series' shelves ask the same question, on the
    same page.
    """
    movie = get_object_or_404(Movie, id=movie_id)
    entry = Watchlist.objects.live().filter(user=request.user, movie=movie).first()
    if not asks_before_retracting(entry):
        raise Http404("Nothing here needs confirming")
    if request.method != "POST":
        return render(
            request,
            "moviebuff/retract_confirm.html",
            {
                "action": reverse("retract_watchlist", args=[movie.id]),
                "stylesheet": "movies/movie_details.css",
                "title": _("Take it off your watchlist"),
                "question": _("Take %(label)s off your watchlist?")
                % {"label": movie.display_title},
                "published_on": formats.date_format(
                    timezone.localtime(stated_at(entry)), "DATE_FORMAT"
                ),
                "back_url": reverse("movie_details", args=[movie.id]),
                "trail": [],
            },
        )
    forget = bool(request.POST.get("forget"))
    unshelve_movie(request.user, movie, forget=forget)
    messages.success(
        request,
        _("Taken off, and the post deleted.")
        if forget
        else _("Taken off. Your post stays where it was published."),
    )
    return redirect("movie_details", movie_id=movie.id)


@login_required
@require_POST
def add_watched(request, movie_id):
    """Log a movie today, without asking for anything else."""
    movie = get_object_or_404(Movie, id=movie_id)
    if not Watched.objects.filter(user=request.user, movie=movie).exists():
        Watched.objects.create(user=request.user, movie=movie, watched_date=timezone.now())
    return redirect("movie_details", movie_id=movie_id)


@login_required
@require_POST
def remove_watched(request, entry_id):
    """Take one viewing out of the member's diary, by the shelf rule.

    A viewing of the last hour is a slip and takes its note down with it; an older
    one stops counting anywhere and keeps its note published, unless the member
    asked otherwise on the page that offers the choice.
    """
    entry = get_object_or_404(Watched, id=entry_id, user=request.user)
    movie_id = entry.movie_id
    retract(entry, forget=bool(request.POST.get("forget")))
    return redirect("movie_details", movie_id=movie_id)


@login_required
def retract_watched(request, entry_id):
    """Ask what becomes of the post before an old viewing leaves the diary."""
    entry = get_object_or_404(Watched, id=entry_id, user=request.user)
    if not asks_before_retracting(entry):
        raise Http404("Nothing here needs confirming")
    if request.method != "POST":
        return render(
            request,
            "moviebuff/retract_confirm.html",
            {
                "action": reverse("retract_watched", args=[entry.id]),
                "stylesheet": "movies/movie_details.css",
                "title": _("Remove from watched"),
                "question": _("Take %(label)s out of your viewings?")
                % {"label": entry.movie.display_title},
                "published_on": formats.date_format(
                    timezone.localtime(stated_at(entry)), "DATE_FORMAT"
                ),
                "back_url": reverse("movie_details", args=[entry.movie_id]),
                "trail": [],
            },
        )
    forget = bool(request.POST.get("forget"))
    retract(entry, forget=forget)
    messages.success(
        request,
        _("Taken off, and the post deleted.")
        if forget
        else _("Taken off. Your post stays where it was published."),
    )
    return redirect("movie_details", movie_id=entry.movie_id)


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
    if request.method == "POST":
        form = WatchedForm(request.POST, instance=entry)
        if form.is_valid():
            form.save()
            messages.success(request, _("Your log has been saved."))
            return redirect("movie_details", movie_id=entry.movie_id)
        messages.error(request, _("Your log could not be saved, please check the form."))
    else:
        form = WatchedForm(instance=entry)

    return render(
        request,
        "movies/add_to_watched.html",
        {"form": form, "movie": entry.movie, "entry": entry},
    )


@login_required
def add_to_watchlist(request, movie_id):
    """Put a movie on a list — the plain watchlist, an existing one, or a new one.

    Every one of these three has always worked; nothing linked here, so the only
    list anybody could reach was the one the movie page toggled.
    """
    movie = get_object_or_404(Movie, id=movie_id)
    if request.method == "POST":
        form = WatchlistForm(request.POST, user=request.user)
        if form.is_valid():
            watchlist_choice = form.cleaned_data["watchlist"]
            if watchlist_choice == "default":
                shelve_movie(request.user, movie)
                messages.success(request, _("Added to your watchlist."))
            elif watchlist_choice == "new":
                new_watchlist = CustomWatchlist.objects.create(
                    name=form.cleaned_data["new_watchlist_name"],
                    description=form.cleaned_data["new_watchlist_description"],
                    created_by=request.user,
                )
                new_watchlist.users.add(request.user)
                CustomWatchlistItem.objects.create(
                    watchlist=new_watchlist, movie=movie, added_by=request.user
                )
                messages.success(
                    request,
                    _("“%(name)s” created, with this movie on it.") % {"name": new_watchlist.name},
                )
            else:
                # A list the reader is not on is not a list they may add to, and
                # the choices the form offered were only ever their own.
                custom_watchlist = get_object_or_404(
                    CustomWatchlist, id=watchlist_choice, users=request.user
                )
                CustomWatchlistItem.objects.get_or_create(
                    watchlist=custom_watchlist,
                    movie=movie,
                    defaults={"added_by": request.user},
                )
                messages.success(
                    request,
                    _("Added to “%(name)s”.") % {"name": custom_watchlist.name},
                )
            # Back to the movie, which is where the reader was and what the
            # message they are about to read is about.
            return redirect("movie_details", movie_id=movie.id)
    else:
        form = WatchlistForm(user=request.user)

    return render(request, "movies/add_to_watchlist.html", {"form": form, "movie": movie})


@login_required
@require_POST
def remove_from_custom_watchlist(request, movie_id, watchlist_id):
    movie = get_object_or_404(Movie, id=movie_id)
    # Scoped to the reader's own lists: without it, the id in the address was
    # enough to take a movie off anybody's.
    custom_watchlist_item = get_object_or_404(
        CustomWatchlistItem,
        watchlist_id=watchlist_id,
        watchlist__users=request.user,
        movie=movie,
    )
    custom_watchlist_item.delete()
    return redirect("movie_details", movie_id=movie.id)


@login_required
@require_POST
def delete_custom_watchlist(request, watchlist_id):
    custom_watchlist = get_object_or_404(CustomWatchlist, id=watchlist_id, users=request.user)
    name = custom_watchlist.name
    custom_watchlist.delete()
    messages.success(request, _("“%(name)s” deleted.") % {"name": name})
    return redirect(f"{reverse('actor', args=[request.user.username])}?tab=lists")


@login_required
def view_custom_watchlist(request, watchlist_id):
    custom_watchlist = get_object_or_404(CustomWatchlist, id=watchlist_id, users=request.user)
    # The card of every movie on the page reads its title, year and poster, so
    # the movie comes back with the row rather than one query per poster.
    custom_watchlist_items = custom_watchlist.items.select_related("movie").order_by("-added_date")
    page_obj, next_page_url = page_of(request, custom_watchlist_items, 12)
    return paged_render(
        request,
        "movies/view_custom_watchlist.html",
        "movies/components/movie_card_list.html",
        {
            "custom_watchlist": custom_watchlist,
            "page_obj": page_obj,
            "next_page_url": next_page_url,
        },
    )


def handle_tmdb_redirect(request, tmdb_id):
    """Take a TMDB movie id to its local page, cataloguing the film the first time.

    The id is the client's to choose, so cataloguing one this server has never
    held is an outbound call anybody can set off by counting — the same spend as
    a search, and counted against the same budget. A film already here is found
    without leaving the building and costs nothing, which is what keeps a reader
    opening the same page twice out of a bound meant for a sweep.
    """
    movie = resolve_movie(PROVIDER_TMDB, tmdb_id)
    if movie is None:
        if response := out_of_budget(request):
            return response
        movie = catalogue_movie(tmdb_id)
    if movie is None:
        # A film out of reach is a page that cannot be shown, not a crash — the
        # same answer a show's own redirect gives.
        raise Http404(_("That film could not be found."))
    return redirect("movie_details", movie_id=movie.id)
