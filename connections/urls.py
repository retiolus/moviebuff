from django.urls import path

from . import unplaced_views, views

urlpatterns = [
    # The kind of server is in the address rather than in the body, so that a
    # panel offering three buttons is three links and not three hidden fields.
    # Checked against the register in the view: a kind nothing here knows is a
    # 404, never a row.
    path("start/<str:service>/", views.connection_start, name="connection_start"),
    path("<int:pk>/save/", views.connection_save, name="connection_save"),
    # Where the member watches, which is the only address under this prefix that
    # is neither dialled from here nor called from there: it is where a link on
    # their own film and series pages points.
    path("<int:pk>/browse/", views.connection_browse, name="connection_browse"),
    path("<int:pk>/regenerate/", views.connection_regenerate, name="connection_regenerate"),
    path("<int:pk>/delete/", views.connection_delete, name="connection_delete"),
    path("<int:pk>/pull/", views.connection_pull, name="connection_pull"),
    # The three steps of pairing by code: ask for one, say it has been approved,
    # give up on it. Three addresses rather than one carrying a step, because
    # each is a different thing to be allowed to do and each is checked as one.
    path("<int:pk>/pair/", views.connection_pair, name="connection_pair"),
    path("<int:pk>/pair/claim/", views.connection_claim, name="connection_claim"),
    path("<int:pk>/pair/drop/", views.connection_unpair, name="connection_unpair"),
    # The other direction: a code this server mints, which a member types into a
    # plugin of ours running on their own machine. Two addresses because asking
    # for one and giving up on it are two things a member does.
    path("<int:pk>/bind/", views.connection_bind, name="connection_bind"),
    path("<int:pk>/bind/drop/", views.connection_drop_code, name="connection_drop_code"),
    # Every server's at once: what a member is sent to sort is one list, wherever it came from.
    path("to-sort/", unplaced_views.unplaced_list, name="unplaced_list"),
    path("<int:pk>/unplaced/confirm/", unplaced_views.unplaced_confirm, name="unplaced_confirm"),
    path(
        "<int:pk>/unplaced/<int:event_pk>/choose/",
        unplaced_views.unplaced_choose,
        name="unplaced_choose",
    ),
    path(
        "<int:pk>/unplaced/<int:event_pk>/name/",
        unplaced_views.unplaced_name,
        name="unplaced_name",
    ),
    path(
        "<int:pk>/unplaced/<int:event_pk>/keep/",
        unplaced_views.unplaced_keep,
        name="unplaced_keep",
    ),
    path(
        "<int:pk>/unplaced/<int:event_pk>/aside/",
        unplaced_views.unplaced_set_aside,
        name="unplaced_set_aside",
    ),
    path("<int:pk>/links/<int:link_pk>/forget/", unplaced_views.link_forget, name="link_forget"),
    # What a member's own media server calls to spend that code. Anonymous like
    # the hook below and for the same reason — a plugin on somebody's machine has
    # no session here — and its whole authentication is the code in the body.
    path("plugin/claim/", views.plugin_claim, name="plugin_claim"),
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
