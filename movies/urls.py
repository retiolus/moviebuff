from django.urls import path

from . import views

urlpatterns = [
    path('search/', views.search_movies, name='search_movies'),
    path('watchlist/toggle/<int:movie_id>/', views.toggle_watchlist, name='toggle_watchlist'),
    path('watched/add/<int:movie_id>/', views.add_to_watched, name='add_to_watched'),
    path('watched/entry/<int:entry_id>/', views.edit_watched, name='edit_watched'),
    path('watched/entry/<int:entry_id>/delete/', views.remove_watched, name='remove_watched'),
    path('watchlist/add/<int:movie_id>/', views.add_to_watchlist, name='add_to_watchlist'),
    path(
        'watchlist/remove/<int:movie_id>/',
        views.remove_from_watchlist,
        name='remove_from_watchlist',
    ),
    path('watchlist/simple/add/<int:movie_id>/', views.add_watchlist, name='add_watchlist'),
    path(
        'watchlist/simple/remove/<int:movie_id>/',
        views.remove_watchlist,
        name='remove_watchlist',
    ),
    path('watched/simple/add/<int:movie_id>/', views.add_watched, name='add_watched'),
    path('details/<int:movie_id>/', views.movie_details, name='movie_details'),
    path('search/tmdb/<int:tmdb_id>/', views.handle_tmdb_redirect, name='handle_movie_redirect'),
    path(
        'custom_watchlist/remove/<int:movie_id>/<int:watchlist_id>/',
        views.remove_from_custom_watchlist,
        name='remove_from_custom_watchlist',
    ),
    path(
        'custom_watchlist/delete/<int:watchlist_id>/',
        views.delete_custom_watchlist,
        name='delete_custom_watchlist',
    ),
    path(
        'custom_watchlist/<int:watchlist_id>/',
        views.view_custom_watchlist,
        name='view_custom_watchlist',
    ),
]
