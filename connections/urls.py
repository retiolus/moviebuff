from django.urls import path

from . import views

urlpatterns = [
    path("start/", views.connection_start, name="connection_start"),
    path("<int:pk>/save/", views.connection_save, name="connection_save"),
    path("<int:pk>/regenerate/", views.connection_regenerate, name="connection_regenerate"),
    path("<int:pk>/delete/", views.connection_delete, name="connection_delete"),
    path("<int:pk>/pull/", views.connection_pull, name="connection_pull"),
    # The one address here a member's own machine calls, and the only one under
    # this prefix that nobody signs in to reach. The secret is in the address
    # because a media server plugin is handed a URL and nothing else — no header,
    # no body of our choosing — so there is nowhere else to put it.
    #
    # Which means it is written down wherever URLs are: an access log records the
    # whole request line, path included, so every event a member's server sends
    # leaves something equivalent to write access to their account in this
    # server's logs. A path segment is no better hidden than a query string would
    # be. What answers it is not code but the log format on the server in front,
    # which has to be told to drop this prefix; short of that, rotating the
    # secret is a member's own remedy and the panel offers it.
    path("hook/<str:secret>/", views.connection_hook, name="connection_hook"),
]
