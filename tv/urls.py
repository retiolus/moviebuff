from django.urls import path
from django.views.generic.base import RedirectView

from . import views

urlpatterns = [
    # There is no TV section any more: a member's shows sit on their own page
    # beside their films, and a show is found through the one search. The old
    # landing forwards to that page rather than 404 for a bookmark or shortcut.
    path(
        "",
        RedirectView.as_view(pattern_name="my_movies", permanent=False),
        name="tv_home",
    ),
    # Series search folded into the one catalogue search; the show-only address
    # forwards its words there for anything that still points at it.
    path(
        "search/",
        RedirectView.as_view(pattern_name="search", query_string=True),
        name="tv_search",
    ),
    path("tmdb/<int:tmdb_id>/", views.tv_tmdb_redirect, name="tv_tmdb_redirect"),
    path("show/<int:show_id>/", views.tv_show, name="tv_show"),
    path(
        "show/<int:show_id>/season/<int:season_number>/",
        views.tv_season,
        name="tv_season",
    ),
    path("episode/<int:episode_id>/", views.tv_episode, name="tv_episode"),
    path("ratings/<str:level>/<int:subject_id>/", views.tv_ratings, name="tv_ratings"),
    path("shelf/<str:level>/<int:subject_id>/set/", views.tv_set_shelf, name="tv_set_shelf"),
    path(
        "shelf/<str:level>/<int:subject_id>/clear/",
        views.tv_clear_shelf,
        name="tv_clear_shelf",
    ),
    path(
        "watched/<str:level>/<int:subject_id>/",
        views.tv_mark_watched,
        name="tv_mark_watched",
    ),
    path(
        "watched/<str:level>/<int:subject_id>/remove/",
        views.tv_unmark_watched,
        name="tv_unmark_watched",
    ),
    path("log/<str:level>/<int:subject_id>/", views.tv_log, name="tv_log"),
    path(
        "watch/<str:level>/<int:subject_id>/quick/",
        views.tv_quick_watch,
        name="tv_quick_watch",
    ),
    path("watch/<int:watch_id>/edit/", views.tv_edit_watch, name="tv_edit_watch"),
    path("watch/<int:watch_id>/delete/", views.tv_delete_watch, name="tv_delete_watch"),
]
