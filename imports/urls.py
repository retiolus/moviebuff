from django.urls import path

from . import views

urlpatterns = [
    path("start/", views.start, name="import_start"),
    path("<int:job_id>/", views.review, name="import_review"),
    path("<int:job_id>/confirm/", views.confirm, name="import_confirm"),
    path("<int:job_id>/resume/", views.resume, name="import_resume"),
    path("<int:job_id>/discard/", views.discard, name="import_discard"),
    path("item/<int:item_id>/find/", views.find, name="import_find"),
    path("item/<int:item_id>/choose/", views.choose, name="import_choose"),
    path("item/<int:item_id>/skip/", views.skip, name="import_skip"),
]
