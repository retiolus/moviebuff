import time
from django.db.models import Avg
from django.core.paginator import Paginator
from django.shortcuts import render, get_object_or_404, redirect
from django.http import JsonResponse
from django.template.loader import render_to_string
from django.utils import timezone
from django.views.decorators.http import require_POST
from django.contrib.auth.decorators import login_required
from django.utils.html import escape, format_html
from django.utils.timesince import timesince
from django.urls import reverse
from .models import Movie, Watched, Watchlist, CustomWatchlist, CustomWatchlistItem
from .utils import tmdb_poster_url
from activities.utils import build_activity_content
from connectors.tmdb_connector import TMDbConnector
from django.conf import settings
from .forms import WatchedForm, WatchlistForm, ReviewForm
from fedi.models import FediReply

def search_movies(request):
    query = request.GET.get('q')
    if query:
        tmdb_connector = TMDbConnector(api_key=settings.TMDB_API_KEY)
        results = tmdb_connector.search_movie(query)
        for m in results:
            m["poster_url_card"] = tmdb_poster_url(m.get("poster_path"), size="w342")
        paginator = Paginator(results, 10)
        page_number = request.GET.get('page')
        page_obj = paginator.get_page(page_number)

        if request.headers.get('x-requested-with') == 'XMLHttpRequest':
            html = render_to_string(
                'movies/components/search_result_cards.html',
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
        (current_time - movie.last_updated > 86400)  # Update if older than 24 hours
    )

    if data_missing:
        tmdb_connector = TMDbConnector(api_key=settings.TMDB_API_KEY)
        movie_data = tmdb_connector.get_movie_details(movie.tmdb_id)

        movie.title = movie_data.get('title', movie.title)
        movie.overview = movie_data.get('overview', movie.overview)
        movie.release_date = movie_data.get('release_date', movie.release_date)
        movie.original_language = movie_data.get('original_language', movie.original_language)
        movie.budget = movie_data.get('budget', movie.budget)
        movie.runtime = movie_data.get('runtime', movie.runtime)
        movie.tmdb_vote_average = movie_data.get('vote_average', movie.tmdb_vote_average)
        movie.tmdb_vote_count = movie_data.get('vote_count', movie.tmdb_vote_count)
        movie.imdb_id = movie_data.get('imdb_id', movie.imdb_id)
        movie.tmdb_poster_path = movie_data.get('poster_path', movie.poster_path)
        movie.last_updated = current_time
        movie.save()

    user_activity = None
    if request.user.is_authenticated:
        in_watchlist = Watchlist.objects.filter(user=request.user, movie=movie).exists()
        watched_entry = Watched.objects.filter(user=request.user, movie=movie).first()
        form = ReviewForm(instance=watched_entry)
        if watched_entry and (watched_entry.review or watched_entry.rating is not None):
            activity = watched_entry.activity
            created = getattr(activity, "created_at", watched_entry.watched_date)
            note_id = getattr(watched_entry, "ap_object_id", None)
            if not note_id and activity:
                note_id = activity.payload.get("object", {}).get("id")
            visibility = getattr(activity, "visibility", "public").capitalize()
            replies = 0
            if note_id:
                replies = FediReply.objects.filter(
                    parent_note_id=note_id, deleted_at__isnull=True
                ).count()
            meta = format_html(
                '<time datetime="{}" title="{}">{} ago</time> • <a href="{}">Permalink</a> • <a href="{}">{} replies</a> • {}',
                created.isoformat(),
                created.strftime("%Y-%m-%d %H:%M"),
                timesince(created),
                note_id,
                note_id,
                replies,
                visibility,
            )
            headline_text = (
                f"{movie.title} ({movie.release_date.year})"
                if movie.release_date
                else movie.title
            )
            headline_href = reverse("movie_details", args=[movie.id])
            user_activity = {
                "headline_text": headline_text,
                "headline_href": headline_href,
                "thumb_url": movie.poster_url_small,
                "body_html": build_activity_content(watched_entry),
                "meta": meta,
            }
    else:
        in_watchlist = False
        watched_entry = None
        form = ReviewForm()

    reviews_qs = (
        Watched.objects.filter(movie=movie, review__isnull=False)
        .exclude(review__exact="")
        .order_by('-watched_date')
    )
    if request.user.is_authenticated:
        reviews_qs = reviews_qs.exclude(user=request.user)
    reviews = [
        {
            "user": r.user,
            "watched_date": r.watched_date,
            "content_html": build_activity_content(r),
        }
        for r in reviews_qs
    ]

    return render(
        request,
        'movies/movie_details.html',
        {
            'movie': movie,
            'in_watchlist': in_watchlist,
            'watched_entry': watched_entry,
            'form': form,
            'reviews': reviews,
            'user_activity': user_activity,
        },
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
    movie = get_object_or_404(Movie, id=movie_id)
    Watched.objects.get_or_create(
        user=request.user, movie=movie, defaults={'watched_date': timezone.now()}
    )
    return redirect('movie_details', movie_id=movie_id)


@login_required
@require_POST
def save_review(request, movie_id):
    movie = get_object_or_404(Movie, id=movie_id)
    watched, _ = Watched.objects.get_or_create(
        user=request.user, movie=movie, defaults={'watched_date': timezone.now()}
    )
    form = ReviewForm(request.POST, instance=watched)
    if form.is_valid():
        form.save()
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
@require_POST
def toggle_watched(request, movie_id):
    movie = get_object_or_404(Movie, id=movie_id)
    entry = Watched.objects.filter(user=request.user, movie=movie).first()
    if entry:
        entry.delete()
        return JsonResponse({
            'success': True,
            'message': 'Removed from watched',
            'new_label': 'Add to Watched',
        })
    else:
        Watched.objects.create(user=request.user, movie=movie, watched_date=timezone.now())
        return JsonResponse({
            'success': True,
            'message': 'Added to watched',
            'new_label': 'Remove from Watched',
        })

def add_to_watched(request, movie_id):
    movie = get_object_or_404(Movie, id=movie_id)
    existing = Watched.objects.filter(user=request.user, movie=movie).first()
    if request.method == 'POST':
        form = WatchedForm(request.POST)
        if form.is_valid():
            is_rewatch = form.cleaned_data.get('is_rewatch')
            instance = form.save(commit=False)
            if existing:
                if is_rewatch:
                    existing.rewatch_count += 1
                existing.watched_date = instance.watched_date
                existing.rating = form.cleaned_data.get('rating')
                existing.review = form.cleaned_data.get('review')
                existing.save()
            else:
                instance.user = request.user
                instance.movie = movie
                instance.save()

            return redirect('dashboard')
    else:
        form = WatchedForm()

    return render(request, 'movies/add_to_watched.html', {'form': form, 'movie': movie, 'existing': existing})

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

def remove_from_watched(request, movie_id):
    watched_entry = get_object_or_404(Watched, movie_id=movie_id, user=request.user)
    watched_entry.delete()
    return redirect('dashboard')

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

def view_all_watched(request):
    watched_movies = Watched.objects.filter(user=request.user).order_by('-watched_date')
    paginator = Paginator(watched_movies, 12)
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

    return render(request, 'movies/view_all_watched.html', {'page_obj': page_obj})

def view_all_watchlist(request):
    watchlist_movies = Watchlist.objects.filter(user=request.user).order_by('-added_date')
    paginator = Paginator(watchlist_movies, 12)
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

    return render(request, 'movies/view_all_watchlist.html', {'page_obj': page_obj})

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
            release_date=movie_data['release_date'],
            tmdb_poster_path=movie_data['poster_path']
        )
        return redirect('movie_details', movie_id=movie.id)


@login_required
@require_POST
def update_rating(request, movie_id):
    movie = get_object_or_404(Movie, id=movie_id)
    try:
        rating = float(request.POST.get('rating'))
    except (TypeError, ValueError):
        return JsonResponse({
            'success': False,
            'message': 'Invalid rating'
        }, status=400)

    watched, _ = Watched.objects.get_or_create(
        user=request.user,
        movie=movie,
        defaults={'watched_date': timezone.now()}
    )
    watched.rating = rating
    watched.save()

    return JsonResponse({
        'success': True,
        'message': 'Rating saved',
        'rating': rating
    })


@login_required
@require_POST
def submit_review(request, movie_id):
    movie = get_object_or_404(Movie, id=movie_id)
    review_text = request.POST.get('review', '').strip()

    if not review_text:
        return JsonResponse({
            'success': False,
            'message': 'Review cannot be empty'
        }, status=400)

    if len(review_text) > 300:
        return JsonResponse({
            'success': False,
            'message': 'Review too long'
        }, status=400)

    watched, _ = Watched.objects.get_or_create(
        user=request.user,
        movie=movie,
        defaults={'watched_date': timezone.now()}
    )
    watched.review = escape(review_text)
    watched.save()

    return JsonResponse({
        'success': True,
        'message': 'Review saved',
        'review': watched.review
    })