from django.urls import path

from . import views

urlpatterns = [
    path("notifications/", views.notifications, name="notifications"),
    # What a page open in front of somebody asks for every so often. Under the
    # page it refreshes, because that is what it is about.
    path("notifications/count", views.notification_count, name="notification_count"),
    # What a page says as it goes out of view.
    path("notifications/left", views.notification_page_left, name="notification_page_left"),
    # Where tapping a push leads first.
    path("notifications/<int:pk>/open", views.open_notification, name="open_notification"),
    # Where a browser says how to reach it, and where it takes that back.
    path("notifications/devices", views.remember_device, name="remember_device"),
    path("notifications/devices/forget", views.forget_device, name="forget_device"),
]
