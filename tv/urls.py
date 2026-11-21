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
    # Every review of a subject, where its own page shows only the first
    # screenful. Two addresses and not one with two paginated lists on it: each
    # answers for one list, so "show more" is never ambiguous.
    path(
        "reviews/<str:level>/<int:subject_id>/",
        views.tv_review_page,
        {"whose": "members"},
        name="tv_reviews",
    ),
    path(
        "reviews/<str:level>/<int:subject_id>/elsewhere/",
        views.tv_review_page,
        {"whose": "peers"},
        name="tv_remote_reviews",
    ),
    # The two axes a member's standing is read along, each with its own routes:
    # what they mean to watch, and how far they have got. See tv.models.
    path(
        "watchlist/<str:level>/<int:subject_id>/add/",
        views.tv_watchlist_add,
        name="tv_watchlist_add",
    ),
    path(
        "watchlist/<str:level>/<int:subject_id>/remove/",
        views.tv_watchlist_remove,
        name="tv_watchlist_remove",
    ),
    path(
        "progress/<str:level>/<int:subject_id>/set/",
        views.tv_set_progress,
        name="tv_set_progress",
    ),
    path(
        "retract/<str:axis>/<str:level>/<int:subject_id>/",
        views.tv_retract,
        name="tv_retract",
    ),
    path(
        "progress/<str:level>/<int:subject_id>/clear/",
        views.tv_clear_progress,
        name="tv_clear_progress",
    ),
    path(
        "watched/<str:level>/<int:subject_id>/",
        views.tv_mark_watched,
        name="tv_mark_watched",
    ),
    path(
        "catch-up/<str:level>/<int:subject_id>/",
        views.tv_catch_up,
        name="tv_catch_up",
    ),
    path(
        "watched/<str:level>/<int:subject_id>/remove/",
        views.tv_unmark_watched,
        name="tv_unmark_watched",
    ),
    path("log/<str:level>/<int:subject_id>/", views.tv_log, name="tv_log"),
    path("again/<str:level>/<int:subject_id>/", views.tv_watch_again, name="tv_watch_again"),
    path(
        "watch/<str:level>/<int:subject_id>/quick/",
        views.tv_quick_watch,
        name="tv_quick_watch",
    ),
    path("watch/<int:watch_id>/edit/", views.tv_edit_watch, name="tv_edit_watch"),
    path("watch/<int:watch_id>/delete/", views.tv_delete_watch, name="tv_delete_watch"),
]
