from django.urls import path

from . import plex_views, views

urlpatterns = [
    path("start/", views.start, name="import_start"),
    path("plex/sign-in/", plex_views.sign_in, name="import_plex_sign_in"),
    path("plex/back/", plex_views.back, name="import_plex_back"),
    path("plex/read/", plex_views.read, name="import_plex_read"),
    path("plex/cancel/", plex_views.cancel, name="import_plex_cancel"),
    path("<int:job_id>/", views.review, name="import_review"),
    path("<int:job_id>/confirm/", views.confirm, name="import_confirm"),
    path("<int:job_id>/ticks/", views.ticks, name="import_ticks"),
    path("<int:job_id>/finish/", views.finish, name="import_finish"),
    path("<int:job_id>/resume/", views.resume, name="import_resume"),
    path("<int:job_id>/discard/", views.discard, name="import_discard"),
    path("item/<int:item_id>/find/", views.find, name="import_find"),
    path("item/<int:item_id>/choose/", views.choose, name="import_choose"),
    path("item/<int:item_id>/skip/", views.skip, name="import_skip"),
]
