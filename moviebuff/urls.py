"""moviebuff URL Configuration"""

from django.contrib import admin
from django.templatetags.static import static
from django.urls import include, path
from django.views.generic.base import RedirectView, TemplateView

from moderation.views import report_form, standing
from moviebuff import bring_from, plugin_release
from moviebuff import search as search_views
from moviebuff.pwa import views as pwa_views

urlpatterns = [
    # The admin's own sign-in asks for a password and nothing more, so it would
    # be a way around the second step; it sends to the site's sign-in instead,
    # carrying where to come back to.
    path(
        "admin/login/",
        RedirectView.as_view(pattern_name="login", query_string=True),
        name="admin_login_elsewhere",
    ),
    # Its password change asks for the old password alone, which is how a
    # borrowed session would shut out the owner whatever the second step says.
    path(
        "admin/password_change/",
        RedirectView.as_view(pattern_name="password_change"),
        name="admin_password_change_elsewhere",
    ),
    path("admin/", admin.site.urls),
    # One search across the whole catalogue — movies and series together, and
    # people behind the @ prefix. The movie- and show-only addresses that came
    # before it redirect here (see movies/urls.py and tv/urls.py).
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
    path(
        "favicon.ico",
        RedirectView.as_view(url=static("img/pwa/favicon.ico")),
        name="favicon",
    ),
    # One page per service a member brings their films from, reached from the
    # Import and Connections tabs and, being whole on its own, from anywhere else.
    path("settings/from/<slug:key>/", bring_from.bring_from, name="bring_from"),
    path("", include("users.urls")),
    # What happened to a member while they were away. At the root, beside the
    # feed, because it is one of the three places the bar leads.
    path("", include("notifications.urls")),
    path("movies/", include("movies.urls")),
    path("tv/", include("tv.urls")),
    path("lists/", include("lists.urls")),
    path("people/", include("people.urls")),
    # Bringing a history in from another service. It starts in Settings, which
    # is where a member looks for it, and the pages it opens are its own.
    path("imports/", include("imports.urls")),
    # A member's own media server, and the one address on this site it calls.
    # Mounted at the root rather than under Settings because that address is
    # typed into another machine and then left there for years: the shorter it
    # is, the fewer ways it is mistyped, and it must never move again.
    path("connections/", include("connections.urls")),
    # Beside /admin/ rather than inside it: Django's admin is the operator's tool
    # for this server's tables, this is the staff's for its people and peers.
    path("moderation/", include("moderation.urls")),
    # What anybody reads about this server, written by its staff from /moderation/.
    path("about/", include("moderation.urls_public")),
    # A member's report, where the account and post menus have always sent it.
    path("accounts/report", report_form.report, name="report_account"),
    # What the moderators decided about the member, and how far they keep them back:
    # the one page a suspended member can open.
    path("accounts/standing/", standing.account_standing, name="account_standing"),
    path(
        "accounts/standing/appeal/<int:decision_id>/",
        standing.account_appeal,
        name="account_appeal",
    ),
    # The plugin's own repository, which is the address a Jellyfin administrator
    # adds once. Two files and no more: the manifest a server reads, and the
    # archive it names.
    path("jellyfin/manifest.json", plugin_release.manifest, name="plugin_manifest"),
    path("jellyfin/<str:name>", plugin_release.archive, name="plugin_archive"),
]
urlpatterns.append(path("", include("fedi.urls")))
