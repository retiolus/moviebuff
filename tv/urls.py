from django.urls import path

from . import views

urlpatterns = [
    path("", views.tv_home, name="tv_home"),
    path("search/", views.tv_search, name="tv_search"),
    path("tmdb/<int:tmdb_id>/", views.tv_tmdb_redirect, name="tv_tmdb_redirect"),
    path("show/<int:show_id>/", views.tv_show, name="tv_show"),
    path(
        "show/<int:show_id>/season/<int:season_number>/",
        views.tv_season,
        name="tv_season",
    ),
    path("episode/<int:episode_id>/", views.tv_episode, name="tv_episode"),
    path("shelf/<str:level>/<int:subject_id>/set/", views.tv_set_shelf, name="tv_set_shelf"),
    path(
        "shelf/<str:level>/<int:subject_id>/clear/",
        views.tv_clear_shelf,
        name="tv_clear_shelf",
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
