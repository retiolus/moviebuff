from django.urls import path

from . import views

urlpatterns = [
    path("<int:person_id>/", views.person, name="person"),
    path("tmdb/<int:tmdb_id>/", views.person_tmdb_redirect, name="person_tmdb"),
    path("credits/<str:kind>/<int:subject_id>/", views.subject_credits, name="subject_credits"),
]
