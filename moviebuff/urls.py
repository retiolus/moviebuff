from django.contrib import admin
from django.urls import include, path
from django.views.generic.base import RedirectView, TemplateView

from moderation.views import report_form, standing
from moviebuff import bring_from, landing, plugin_release, up_next, welcome
from moviebuff import search as search_views
from moviebuff.pwa import views as pwa_views

urlpatterns = [
    # The admin's own sign-in asks for a password alone, a way around the second step: it sends to
    # the site's sign-in.
    path(
        "admin/login/",
        RedirectView.as_view(pattern_name="login", query_string=True),
        name="admin_login_elsewhere",
    ),
    # Its password change asks for the old password alone: a borrowed session could lock out the
    # owner.
    path(
        "admin/password_change/",
        RedirectView.as_view(pattern_name="password_change"),
        name="admin_password_change_elsewhere",
    ),
    path("admin/", admin.site.urls),
    # One search across movies, series and (behind @) people; the movie- and show-only addresses
    # redirect here.
    path("search/", search_views.search, name="search"),
    path("search/suggest/", search_views.suggest, name="search_suggest"),
    path(
        "robots.txt",
        TemplateView.as_view(template_name="robots.txt", content_type="text/plain"),
        name="robots_txt",
    ),
    # The worker is served from the root: nothing below it may fall outside its scope.
    path("sw.js", pwa_views.service_worker, name="service_worker"),
    path("manifest.webmanifest", pwa_views.manifest, name="manifest"),
    path("offline/", pwa_views.offline, name="offline"),
    path("favicon.ico", pwa_views.favicon, name="favicon"),
    # One page per service a member brings their films from, reached from the Import and Connections
    # tabs.
    path("settings/from/<slug:key>/", bring_from.bring_from, name="bring_from"),
    path("", landing.home, name="home"),
    path("welcome/", welcome.welcome, name="welcome"),
    path("up-next/", up_next.up_next, name="up_next"),
    path("", include("users.urls")),
    # At the root, beside the feed: one of the three places the bar leads.
    path("", include("notifications.urls")),
    path("movies/", include("movies.urls")),
    path("tv/", include("tv.urls")),
    path("lists/", include("lists.urls")),
    path("people/", include("people.urls")),
    path("recap/", include("recap.urls")),
    # Starts in Settings, where a member looks; the pages it opens are its own.
    path("imports/", include("imports.urls")),
    # The one address a member's media server calls: typed into another machine for years, so short
    # and never moved.
    path("connections/", include("connections.urls")),
    # Beside /admin/, not in it: the admin is the operator's tool for tables, this is the staff's
    # for people and peers.
    path("moderation/", include("moderation.urls")),
    # Written by the staff from /moderation/.
    path("about/", include("moderation.urls_public")),
    # A member's report, where the account and post menus send it.
    path("accounts/report", report_form.report, name="report_account"),
    # What the moderators decided about the member: the one page a suspended member can open.
    path("accounts/standing/", standing.account_standing, name="account_standing"),
    path(
        "accounts/standing/appeal/<int:decision_id>/",
        standing.account_appeal,
        name="account_appeal",
    ),
    # The address a Jellyfin administrator adds once: the manifest and the archive it names.
    path("jellyfin/manifest.json", plugin_release.manifest, name="plugin_manifest"),
    path("jellyfin/<str:name>", plugin_release.archive, name="plugin_archive"),
]
urlpatterns.append(path("", include("fedi.urls")))
