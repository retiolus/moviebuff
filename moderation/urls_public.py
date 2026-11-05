from django.urls import path

from .views import public

urlpatterns = [
    path("", public.about, name="about"),
    path("terms/", public.terms, name="about_terms"),
    path("privacy/", public.privacy, name="about_privacy"),
    path("legal/", public.legal, name="about_legal"),
    path(
        "announcements/<int:announcement_id>/dismiss/",
        public.announcement_dismiss_view,
        name="announcement_dismiss",
    ),
]
