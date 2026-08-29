from django.urls import path

from . import views

urlpatterns = [
    path("notifications/", views.notifications, name="notifications"),
    # What a page open in front of somebody asks for every so often. Under the
    # page it refreshes, because that is what it is about.
    path("notifications/count", views.count, name="notification_count"),
]
