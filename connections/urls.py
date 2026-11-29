from django.urls import path

from . import unplaced_views, views

urlpatterns = [
    # The kind of server is in the address, checked against the register in the view: unknown is a
    # 404.
    path("start/<str:service>/", views.connection_start, name="connection_start"),
    path("<int:pk>/save/", views.connection_save, name="connection_save"),
    # Where the member watches: neither dialled from here nor called from there, a link target.
    path("<int:pk>/browse/", views.connection_browse, name="connection_browse"),
    path("<int:pk>/regenerate/", views.connection_regenerate, name="connection_regenerate"),
    path("<int:pk>/delete/", views.connection_delete, name="connection_delete"),
    path("<int:pk>/pull/", views.connection_pull, name="connection_pull"),
    # The three steps of pairing by code, each its own address and its own check.
    path("<int:pk>/pair/", views.connection_pair, name="connection_pair"),
    path("<int:pk>/pair/claim/", views.connection_claim, name="connection_claim"),
    path("<int:pk>/pair/drop/", views.connection_unpair, name="connection_unpair"),
    # A code this server mints, which a member types into our plugin on their own machine.
    path("<int:pk>/bind/", views.connection_bind, name="connection_bind"),
    path("<int:pk>/bind/drop/", views.connection_drop_code, name="connection_drop_code"),
    # Plex instead: a sign-in on Plex's own page, and the page it sends the member back to.
    path("<int:pk>/plex/", views.plex_sign_in, name="plex_sign_in"),
    path("<int:pk>/plex/back/", views.plex_back, name="plex_back"),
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
    # Spends that code. Anonymous like the hook (a plugin has no session): the code is its whole
    # authentication.
    path("plugin/claim/", views.plugin_claim, name="plugin_claim"),
    # The secret is in the path (a plugin is handed a URL and nothing else), and access logs record
    # it: the front server must drop this prefix; else rotate.
    path("hook/<str:secret>/", views.connection_hook, name="connection_hook"),
]
