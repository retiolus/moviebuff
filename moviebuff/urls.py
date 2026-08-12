"""moviebuff URL Configuration"""

from django.contrib import admin
from django.templatetags.static import static
from django.urls import include, path
from django.views.generic.base import RedirectView

from moviebuff.pwa import views as pwa_views

urlpatterns = [
    path("admin/", admin.site.urls),
    # The worker is served from the root: nothing below it may fall outside its scope.
    path("sw.js", pwa_views.service_worker, name="service_worker"),
    path("manifest.webmanifest", pwa_views.manifest, name="manifest"),
    path("offline/", pwa_views.offline, name="offline"),
    path(
        "favicon.ico",
        RedirectView.as_view(url=static("img/pwa/favicon.ico")),
        name="favicon",
    ),
    path("", include("users.urls")),
    path("movies/", include("movies.urls")),
    path("tv/", include("tv.urls")),
]
urlpatterns.append(path("", include("fedi.urls")))
