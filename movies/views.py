import time
from django.contrib import messages
from django.core.paginator import Paginator
from django.shortcuts import render, get_object_or_404, redirect
from django.http import JsonResponse
from django.urls import reverse
from django.template.loader import render_to_string
from django.utils import timezone
from django.utils.translation import gettext as _
from django.utils.translation import ngettext
from django.views.decorators.http import require_POST
from django.contrib.auth.decorators import login_required
from django.utils.html import escape, format_html
from django.utils.timesince import timesince
from .models import Movie, Watched, Watchlist, CustomWatchlist, CustomWatchlistItem
from .selectors import (
    federated_rating,
    federated_reviews,
    film_diary,
    film_reviews,
    logged_entry,
    member_rating,
)
from .services import attach_directors
from .utils import tmdb_poster_url
from connectors.tmdb_connector import TMDbConnector
from django.conf import settings
from .forms import WatchedForm, WatchlistForm
from fedi.models import FediReply
from fedi.services.movies import movie_ap_object
from fedi.utils import wants_activitypub

def search_movies(request):
    query = request.GET.get('q')
    if query and query.startswith('@'):
        from users.views import search_profiles
        return search_profiles(request)
    if query:
        tmdb_connector = TMDbConnector(api_key=settings.TMDB_API_KEY)
        results = tmdb_connector.search_movie(query)
        for m in results:
            m["poster_url_thumb"] = tmdb_poster_url(m.get("poster_path"), size="w185")
        paginator = Paginator(results, 10)
        page_number = request.GET.get('page')
        page_obj = paginator.get_page(page_number)
        # Only for the ten results about to be shown: the credits of a whole TMDB page
        # would be twice the calls for results nobody has scrolled to.
        attach_directors(page_obj.object_list)

        if request.headers.get('x-requested-with') == 'XMLHttpRequest':
            html = render_to_string(
                'movies/components/search_result_rows.html',
                {'page_obj': page_obj},
                request=request,
            )
            next_url = None
            if page_obj.has_next():
                next_url = (
                    f"{request.path}?page={page_obj.next_page_number}&q={escape(query)}"
                )
            return JsonResponse({'html': html, 'next_url': next_url})

        return render(request, 'movies/search_results.html', {'page_obj': page_obj, 'query': query})
    return render(request, 'movies/search_results.html')

def movie_details(request, movie_id):
    movie = get_object_or_404(Movie, id=movie_id)

    # ActivityPub §3.2: the same address answers with the film itself when a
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
    diary = []
    last_rating = None
    own_log = None
    if request.user.is_authenticated:
        in_watchlist = Watchlist.objects.filter(user=request.user, movie=movie).exists()
        own_log = logged_entry(movie, request.user)
        diary = [
            _review_row(entry, own=True, meta=_federation_meta(entry))
            for entry in film_diary(movie, request.user)
        ]
        # A rewatch logged without a rating does not undo the last one given.
        last_rating = next((row['rating'] for row in diary if row['rating'] is not None), None)

    reviews = [
        _review_row(entry)
        for entry in film_reviews(
            movie, exclude_user=request.user if request.user.is_authenticated else None
        )
    ]

    average, rating_count = member_rating(movie)
    fedi_average, fedi_rating_count = federated_rating(movie)

    return render(
        request,
        'movies/movie_details.html',
        {
            'movie': movie,
            'in_watchlist': in_watchlist,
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
    """Shape a review read from a peer for the film page."""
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
    """Log a film today, without asking for anything else."""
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
@require_POST
def toggle_watchlist(request, movie_id):
    movie = get_object_or_404(Movie, id=movie_id)
    entry = Watchlist.objects.filter(user=request.user, movie=movie).first()
    if entry:
        entry.delete()
        return JsonResponse({
            'success': True,
            'message': 'Removed from watchlist',
            'new_label': 'Add to Watchlist',
        })
    else:
        Watchlist.objects.create(user=request.user, movie=movie)
        return JsonResponse({
            'success': True,
            'message': 'Added to watchlist',
            'new_label': 'Remove from Watchlist',
        })


@login_required
def add_to_watched(request, movie_id):
    """Log a film, with an optional rating and an optional review.

    A member gets one log per film: logging a film they already logged reopens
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


def add_to_watchlist(request, movie_id):
    movie = get_object_or_404(Movie, id=movie_id)
    if request.method == 'POST':
        form = WatchlistForm(request.POST, user=request.user)
        if form.is_valid():
            watchlist_choice = form.cleaned_data['watchlist']
            if watchlist_choice == 'default':
                Watchlist.objects.create(user=request.user, movie=movie)
            elif watchlist_choice == 'new':
                new_watchlist = CustomWatchlist.objects.create(
                    name=form.cleaned_data['new_watchlist_name'],
                    description=form.cleaned_data['new_watchlist_description'],
                    created_by=request.user
                )
                new_watchlist.users.add(request.user)
                CustomWatchlistItem.objects.create(watchlist=new_watchlist, movie=movie, added_by=request.user)
            else:
                custom_watchlist = CustomWatchlist.objects.get(id=watchlist_choice)
                CustomWatchlistItem.objects.create(watchlist=custom_watchlist, movie=movie, added_by=request.user)
            return redirect('dashboard')
    else:
        form = WatchlistForm(user=request.user)

    return render(request, 'movies/add_to_watchlist.html', {'form': form, 'movie': movie})

def remove_from_watchlist(request, movie_id):
    watchlist_entry = get_object_or_404(Watchlist, movie_id=movie_id, user=request.user)
    watchlist_entry.delete()
    return redirect('dashboard')

def remove_from_custom_watchlist(request, movie_id, watchlist_id):
    movie = get_object_or_404(Movie, id=movie_id)
    custom_watchlist_item = get_object_or_404(CustomWatchlistItem, watchlist_id=watchlist_id, movie=movie)
    custom_watchlist_item.delete()
    return redirect('movie_details', movie_id=movie.id)

def delete_custom_watchlist(request, watchlist_id):
    custom_watchlist = get_object_or_404(CustomWatchlist, id=watchlist_id, users=request.user)
    custom_watchlist.delete()
    return redirect('dashboard')


def view_custom_watchlist(request, watchlist_id):
    custom_watchlist = get_object_or_404(CustomWatchlist, id=watchlist_id, users=request.user)
    custom_watchlist_items = custom_watchlist.items.all().order_by('-added_date')
    paginator = Paginator(custom_watchlist_items, 12)
    page_number = request.GET.get('page')
    page_obj = paginator.get_page(page_number)

    if request.headers.get('x-requested-with') == 'XMLHttpRequest':
        html = render_to_string(
            'movies/components/movie_card_list.html',
            {'page_obj': page_obj},
            request=request,
        )
        next_url = None
        if page_obj.has_next():
            next_url = f"{request.path}?page={page_obj.next_page_number}"
        return JsonResponse({'html': html, 'next_url': next_url})

    return render(
        request,
        'movies/view_custom_watchlist.html',
        {'custom_watchlist': custom_watchlist, 'page_obj': page_obj},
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
