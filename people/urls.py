from django.urls import path

from . import views

urlpatterns = [
    path("<int:person_id>/", views.person, name="person"),
    path("credits/<str:kind>/<int:subject_id>/", views.subject_credits, name="subject_credits"),
]
