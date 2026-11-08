from django.urls import path

from . import views, views_activitypub

urlpatterns = [
    path("<int:list_id>/", views.list_detail, name="list_detail"),
    # No trailing slash, so the address answers as written: the servers that read it
    # follow no redirect.
    path("<int:list_id>/items", views_activitypub.list_items, name="list_items"),
    path("<int:list_id>/edit/", views.list_edit, name="list_edit"),
    path("<int:list_id>/delete/", views.list_remove, name="list_delete"),
    path("<int:list_id>/share/", views.list_share, name="list_share"),
    path(
        "<int:list_id>/members/<int:member_id>/role/",
        views.list_member_role,
        name="list_member_role",
    ),
    path(
        "<int:list_id>/members/<int:member_id>/remove/",
        views.list_member_remove,
        name="list_member_remove",
    ),
    path(
        "<int:list_id>/entries/<int:entry_id>/delete/",
        views.entry_delete,
        name="list_entry_delete",
    ),
    path(
        "<int:list_id>/entries/<int:entry_id>/move/",
        views.entry_reorder,
        name="list_entry_move",
    ),
    path("<int:list_id>/entries/<int:entry_id>/note/", views.entry_note, name="list_entry_note"),
    # The kind of work is in the address, so the button on a film page and the
    # one on a series page are two links rather than one form with a hidden
    # field; a kind nothing here knows is a 404.
    path("add/<str:kind>/<int:work_id>/", views.list_add, name="list_add"),
    path(
        "<int:list_id>/take-off/<str:kind>/<int:work_id>/",
        views.list_take_off,
        name="list_take_off",
    ),
]
