from django.contrib.auth import views as auth_views
from django.urls import path
from django.views.generic.base import RedirectView

from . import views
from .forms import LoginForm
from .views import logout_view

urlpatterns = [
    path("", views.home, name="home"),
    path("register/", views.register, name="register"),
    path(
        "login/",
        auth_views.LoginView.as_view(
            template_name="users/login.html",
            authentication_form=LoginForm,
        ),
        name="login",
    ),
    path("password_change/", auth_views.PasswordChangeView.as_view(), name="password_change"),
    path(
        "password_change/done/",
        auth_views.PasswordChangeDoneView.as_view(),
        name="password_change_done",
    ),
    path("logout/", logout_view, name="logout"),
    # Not 'movies/': that prefix belongs to the catalogue app, and a member's
    # own page is not part of it.
    path("my-movies/", views.my_movies, name="my_movies"),
    # Where the dashboard was. It showed a subset of what a member's own page
    # shows, under a second name, and the name is what is being retired — but
    # the address was bookmarked, and is on the installed icon of anyone who
    # added it before today.
    path(
        "dashboard/",
        RedirectView.as_view(pattern_name="my_movies", permanent=False),
        name="dashboard",
    ),
    # Where this page answered while the site said "film". Same reason as the
    # dashboard above: the address outlived the word.
    path(
        "films/",
        RedirectView.as_view(pattern_name="my_movies", permanent=False),
        name="my_films_legacy",
    ),
    path("settings/", views.settings_view, name="settings"),
    path("language/", views.set_language, name="set_language"),
    # The one switch a feed carries, next to the feed rather than in Settings:
    # it changes what is on the page being read, and is answered by it.
    path("feed/own-posts/", views.set_feed_own_posts, name="set_feed_own_posts"),
    path("user/<str:username>/delete", views.delete_activity, name="delete_activity"),
]
