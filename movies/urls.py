from django.urls import path
from django.views.generic.base import RedirectView

from . import views

urlpatterns = [
    # The catalogue search's old address: an installed icon or bookmark forwards the words.
    path(
        "search/",
        RedirectView.as_view(pattern_name="search", query_string=True),
        name="search_movies_legacy",
    ),
    path("watched/add/<int:movie_id>/", views.add_to_watched, name="add_to_watched"),
    path("watched/again/<int:movie_id>/", views.watch_again, name="watch_again"),
    path("watched/entry/<int:entry_id>/", views.edit_watched, name="edit_watched"),
    path("watched/entry/<int:entry_id>/delete/", views.remove_watched, name="remove_watched"),
    path(
        "watched/entry/<int:entry_id>/retract/",
        views.retract_watched,
        name="retract_watched",
    ),
    # Where putting a film on a list began: kept for bookmarks.
    path(
        "watchlist/add/<int:movie_id>/",
        RedirectView.as_view(url="/lists/add/movie/%(movie_id)s/", permanent=True),
    ),
    path("watchlist/simple/add/<int:movie_id>/", views.add_watchlist, name="add_watchlist"),
    path(
        "watchlist/simple/retract/<int:movie_id>/",
        views.retract_watchlist,
        name="retract_watchlist",
    ),
    path(
        "watchlist/simple/remove/<int:movie_id>/",
        views.remove_watchlist,
        name="remove_watchlist",
    ),
    path("watched/simple/add/<int:movie_id>/", views.add_watched, name="add_watched"),
    path("details/<int:movie_id>/", views.movie_details, name="movie_details"),
    path("details/<int:movie_id>/ratings/", views.movie_ratings, name="movie_ratings"),
    # Every review of a film, one list per address: "show more" is never ambiguous.
    path(
        "details/<int:movie_id>/reviews/",
        views.movie_review_page,
        {"whose": "members"},
        name="movie_reviews",
    ),
    path(
        "details/<int:movie_id>/reviews/elsewhere/",
        views.movie_review_page,
        {"whose": "peers"},
        name="movie_remote_reviews",
    ),
    path("search/tmdb/<int:tmdb_id>/", views.handle_tmdb_redirect, name="handle_movie_redirect"),
    path(
        "custom_watchlist/<int:watchlist_id>/",
        RedirectView.as_view(url="/lists/%(watchlist_id)s/", permanent=True),
    ),
]
