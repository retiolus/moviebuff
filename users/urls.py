from django.contrib.auth import views as auth_views
from django.urls import path
from django.views.generic.base import RedirectView

from . import views, views_export, views_leaving, views_sign_up, views_two_factor
from .forms import PasswordChangeWithCodeForm
from .views import logout_view

urlpatterns = [
    path("", views.home, name="home"),
    path("register/", views_sign_up.register, name="register"),
    path("register/sent/", views_sign_up.sign_up_sent, name="sign_up_sent"),
    path("register/send-again/", views_sign_up.sign_up_send_again, name="sign_up_send_again"),
    path("register/confirm/<str:token>/", views_sign_up.sign_up_confirm, name="sign_up_confirm"),
    path("invite/<str:code>/", views_sign_up.invite, name="invite"),
    path("login/", views_two_factor.LoginView.as_view(), name="login"),
    path("login/verify/", views_two_factor.login_verify, name="login_verify"),
    path(
        "password_change/",
        auth_views.PasswordChangeView.as_view(form_class=PasswordChangeWithCodeForm),
        name="password_change",
    ),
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
    path("settings/two-factor/", views_two_factor.two_factor_enrol, name="two_factor_enrol"),
    path("settings/two-factor/codes/", views_two_factor.two_factor_codes, name="two_factor_codes"),
    path("settings/two-factor/off/", views_two_factor.two_factor_off, name="two_factor_off"),
    path("settings/leave/", views_leaving.account_leave, name="account_leave"),
    path("accounts/leaving/", views_leaving.account_leaving, name="account_leaving"),
    path(
        "accounts/leaving/cancel/",
        views_leaving.account_leaving_cancel,
        name="account_leaving_cancel",
    ),
    path("settings/export/", views_export.data_export, name="data_export"),
    path(
        "settings/export/<int:pk>/download/",
        views_export.data_export_download,
        name="data_export_download",
    ),
    path("language/", views.set_language, name="set_language"),
    # The one switch a feed carries, next to the feed rather than in Settings:
    # it changes what is on the page being read, and is answered by it.
    path("feed/own-posts/", views.set_feed_own_posts, name="set_feed_own_posts"),
    path("user/<str:username>/delete", views.delete_activity, name="delete_activity"),
]
