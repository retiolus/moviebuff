import time
from django.contrib import messages
from django.shortcuts import render, get_object_or_404, redirect
from django.http import JsonResponse
from django.urls import reverse
from django.utils import timezone
from django.utils.translation import gettext as _
from django.utils.translation import ngettext
from django.views.decorators.http import require_POST
from django.contrib.auth.decorators import login_required
from django.utils.html import format_html
from django.utils.timesince import timesince
from moviebuff.pagination import page_of, paged_render
from .models import Movie, Watched, Watchlist, CustomWatchlist, CustomWatchlistItem
from .selectors import (
    federated_rating,
    federated_reviews,
    logged_entry,
    member_rating,
    movie_diary,
    movie_reviews,
)
from .services import attach_extras
from .utils import tmdb_poster_url
from connectors.tmdb_connector import TMDbConnector
from django.conf import settings
from .forms import WatchedForm, WatchlistForm
from fedi.models import FediReply
from fedi.services.movies import movie_ap_object
from fedi.utils import wants_activitypub

def search_movies(request):
    # The field at the top of every page submits here, and so does the form on
    # this page when it is opened with nothing asked for yet. An address with no
    # words in it is a page inviting a search, not a search that found nothing.
    query = (request.GET.get('q') or '').strip()
    if query.startswith('@'):
        from users.views import search_profiles

        # The words, not the request: both halves of one address have to be
        # looking at the same query, or a handle pasted with a space in front
        # of it is read as a handle here and as something else over there.
        return search_profiles(request, query)
    if query:
        tmdb_connector = TMDbConnector(api_key=settings.TMDB_API_KEY)
        results = tmdb_connector.search_movie(query)
        for m in results:
            m["poster_url_thumb"] = tmdb_poster_url(m.get("poster_path"), size="w185")
        page_obj, next_page_url = page_of(request, results, 10)
        # Only for the ten results about to be shown: the details of a whole TMDB page
        # would be twice the calls for results nobody has scrolled to.
        attach_extras(page_obj.object_list)
        return paged_render(
            request,
            'movies/search_results.html',
            'movies/components/search_result_rows.html',
            {'page_obj': page_obj, 'next_page_url': next_page_url, 'query': query},
        )
    return render(request, 'movies/search_results.html', {'query': ''})

def movie_details(request, movie_id):
    movie = get_object_or_404(Movie, id=movie_id)

    # ActivityPub §3.2: the same address answers with the movie itself when a
    # peer asks for it that way. Served from what is already known — a peer
    # dereferencing an identifier must not set off a call to TMDB.
    if settings.ACTIVITYPUB_ENABLED and wants_activitypub(request):
        response = JsonResponse(
            movie_ap_object(movie), content_type="application/activity+json"
        )
        response["Vary"] = "Accept"
        return response

    # Check if any data is missing or outdated
    current_time = int(time.time())
    data_missing = (
        not movie.overview or
        not movie.release_date or
        not movie.original_language or
        not movie.budget or
        not movie.runtime or
        not movie.tmdb_vote_average or
        not movie.tmdb_vote_count or
        not movie.imdb_id or
        not movie.tmdb_poster_path or
        movie.last_updated is None or
        (current_time - movie.last_updated > 86400)  # Update if older than 24 hours
    )

    if data_missing:
        tmdb_connector = TMDbConnector(api_key=settings.TMDB_API_KEY)
        movie_data = tmdb_connector.get_movie_details(movie.tmdb_id)

        movie.title = movie_data.get('title', movie.title)
        movie.overview = movie_data.get('overview', movie.overview)
        # TMDB sends an empty string when it has no release date; keep whatever
        # we already know rather than storing a blank.
        movie.release_date = movie_data.get('release_date') or movie.release_date
        movie.original_language = movie_data.get('original_language', movie.original_language)
        movie.budget = movie_data.get('budget', movie.budget)
        movie.runtime = movie_data.get('runtime', movie.runtime)
        movie.tmdb_vote_average = movie_data.get('vote_average', movie.tmdb_vote_average)
        movie.tmdb_vote_count = movie_data.get('vote_count', movie.tmdb_vote_count)
        movie.imdb_id = movie_data.get('imdb_id', movie.imdb_id)
        movie.tmdb_poster_path = movie_data.get('poster_path', movie.poster_path)
        movie.last_updated = current_time
        movie.save()
        # TMDB sends dates and numbers as strings and floats. Reload so the
        # template renders them with the types the model declares, instead of
        # the raw API values that only match after a second request.
        movie.refresh_from_db()

    in_watchlist = False
    on_lists = []
    diary = []
    last_rating = None
    own_log = None
    if request.user.is_authenticated:
        in_watchlist = Watchlist.objects.filter(user=request.user, movie=movie).exists()
        # Which of the reader's own lists already hold this movie. Naming them
        # here is what makes a list a place a movie can be taken off again: the
        # only page that could say so never asked.
        on_lists = CustomWatchlist.objects.filter(
            users=request.user, items__movie=movie
        ).distinct()
        own_log = logged_entry(movie, request.user)
        diary = [
            _review_row(entry, own=True, meta=_federation_meta(entry))
            for entry in movie_diary(movie, request.user)
        ]
        # A rewatch logged without a rating does not undo the last one given.
        last_rating = next((row['rating'] for row in diary if row['rating'] is not None), None)

    reviews = [
        _review_row(entry)
        for entry in movie_reviews(
            movie, exclude_user=request.user if request.user.is_authenticated else None
        )
    ]

    average, rating_count = member_rating(movie)
    fedi_average, fedi_rating_count = federated_rating(movie)

    # This address is also the movie's identity in the Fediverse, and it answers
    # a peer with the movie itself. Two representations, so anything caching it
    # is told which one it holds.
    response = render(
        request,
        'movies/movie_details.html',
        {
            'movie': movie,
            'in_watchlist': in_watchlist,
            'on_lists': on_lists,
            'diary': diary,
            'last_watched': diary[0] if diary else None,
            'last_rating': last_rating,
            'form': WatchedForm(instance=own_log) if request.user.is_authenticated else None,
            'reviews': reviews,
            'member_rating_average': average,
            'member_rating_count': rating_count,
            'fedi_reviews': [_remote_review_row(entry) for entry in federated_reviews(movie)],
            'fedi_rating_average': fedi_average,
            'fedi_rating_count': fedi_rating_count,
        },
    )
    response['Vary'] = 'Accept'
    return response


def _review_row(entry, own=False, meta=None):
    """Shape a ``Watched`` entry for the diary and the review list."""
    profile = getattr(entry.user, 'userprofile', None)
    return {
        'id': entry.id,
        'user': entry.user,
        'avatar_url': getattr(profile, 'avatar_url', '') or '',
        'watched_date': entry.watched_date,
        'rating': entry.rating,
        'review': entry.review,
        'own': own,
        'meta': meta,
    }


def _remote_review_row(entry):
    """Shape a review read from a peer for the movie page."""
    actor = entry.remote_actor
    return {
        'handle': f'@{actor.username}@{actor.host}',
        'display_name': actor.display_name or actor.username,
        'avatar_url': actor.avatar_url,
        'profile_url': reverse('remote_profile', args=[actor.host, actor.username]),
        'rating': entry.rating,
        'review': entry.review,
        # A peer only tells us when it was watched if it says so; the date the
        # note was published stands in, rather than showing nothing.
        'date': entry.watched_date or entry.published,
        'permalink': entry.url or entry.ap_id,
    }


def _federation_meta(watched):
    """Return the permalink line of the note a review was published as."""
    activity = watched.activity
    note_id = watched.ap_object_id
    if not note_id and activity:
        note_id = activity.payload.get('object', {}).get('id')
    if not note_id:
        return None
    created = getattr(activity, 'created_at', watched.watched_date)
    replies = FediReply.objects.filter(
        parent_note_id=note_id, deleted_at__isnull=True
    ).count()
    return format_html(
        '<time datetime="{}">{}</time> • <a href="{}">{}</a> • <a href="{}">{}</a> • {}',
        created.isoformat(),
        _('%(age)s ago') % {'age': timesince(created)},
        note_id,
        _('Permalink'),
        note_id,
        ngettext('%(count)s reply', '%(count)s replies', replies) % {'count': replies},
        getattr(activity, 'visibility', 'public').capitalize(),
    )


@login_required
@require_POST
def add_watchlist(request, movie_id):
    movie = get_object_or_404(Movie, id=movie_id)
    Watchlist.objects.get_or_create(user=request.user, movie=movie)
    return redirect('movie_details', movie_id=movie_id)


@login_required
@require_POST
def remove_watchlist(request, movie_id):
    Watchlist.objects.filter(user=request.user, movie_id=movie_id).delete()
    return redirect('movie_details', movie_id=movie_id)


@login_required
@require_POST
def add_watched(request, movie_id):
    """Log a movie today, without asking for anything else."""
    movie = get_object_or_404(Movie, id=movie_id)
    if not Watched.objects.filter(user=request.user, movie=movie).exists():
        Watched.objects.create(user=request.user, movie=movie, watched_date=timezone.now())
    return redirect('movie_details', movie_id=movie_id)


@login_required
@require_POST
def remove_watched(request, entry_id):
    """Delete one viewing from the member's diary."""
    entry = get_object_or_404(Watched, id=entry_id, user=request.user)
    movie_id = entry.movie_id
    entry.delete()
    return redirect('movie_details', movie_id=movie_id)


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
    if request.method == 'POST':
        form = WatchedForm(request.POST, instance=entry)
        if form.is_valid():
            form.save()
            messages.success(request, _("Your log has been saved."))
            return redirect('movie_details', movie_id=entry.movie_id)
        messages.error(request, _("Your log could not be saved, please check the form."))
    else:
        form = WatchedForm(instance=entry)

    return render(
        request,
        'movies/add_to_watched.html',
        {'form': form, 'movie': entry.movie, 'entry': entry},
    )


@login_required
def add_to_watchlist(request, movie_id):
    """Put a movie on a list — the plain watchlist, an existing one, or a new one.

    Every one of these three has always worked; nothing linked here, so the only
    list anybody could reach was the one the movie page toggled.
    """
    movie = get_object_or_404(Movie, id=movie_id)
    if request.method == 'POST':
        form = WatchlistForm(request.POST, user=request.user)
        if form.is_valid():
            watchlist_choice = form.cleaned_data['watchlist']
            if watchlist_choice == 'default':
                Watchlist.objects.get_or_create(user=request.user, movie=movie)
                messages.success(request, _("Added to your watchlist."))
            elif watchlist_choice == 'new':
                new_watchlist = CustomWatchlist.objects.create(
                    name=form.cleaned_data['new_watchlist_name'],
                    description=form.cleaned_data['new_watchlist_description'],
                    created_by=request.user
                )
                new_watchlist.users.add(request.user)
                CustomWatchlistItem.objects.create(watchlist=new_watchlist, movie=movie, added_by=request.user)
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
                    defaults={'added_by': request.user},
                )
                messages.success(
                    request,
                    _("Added to “%(name)s”.") % {"name": custom_watchlist.name},
                )
            # Back to the movie, which is where the reader was and what the
            # message they are about to read is about.
            return redirect('movie_details', movie_id=movie.id)
    else:
        form = WatchlistForm(user=request.user)

    return render(request, 'movies/add_to_watchlist.html', {'form': form, 'movie': movie})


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
    return redirect('movie_details', movie_id=movie.id)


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
    custom_watchlist_items = (
        custom_watchlist.items.select_related('movie').order_by('-added_date')
    )
    page_obj, next_page_url = page_of(request, custom_watchlist_items, 12)
    return paged_render(
        request,
        'movies/view_custom_watchlist.html',
        'movies/components/movie_card_list.html',
        {
            'custom_watchlist': custom_watchlist,
            'page_obj': page_obj,
            'next_page_url': next_page_url,
        },
    )

def handle_tmdb_redirect(request, tmdb_id):
    movie = Movie.objects.filter(tmdb_id=tmdb_id).first()
    if movie:
        return redirect('movie_details', movie_id=movie.id)
    else:
        tmdb_connector = TMDbConnector(api_key=settings.TMDB_API_KEY)
        movie_data = tmdb_connector.get_movie_details(tmdb_id)
        movie = Movie.objects.create(
            tmdb_id=movie_data['id'],
            title=movie_data['title'],
            overview=movie_data['overview'],
            release_date=movie_data.get('release_date') or None,
            tmdb_poster_path=movie_data['poster_path']
        )
        return redirect('movie_details', movie_id=movie.id)
