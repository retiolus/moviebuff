from django.urls import path

from . import views

urlpatterns = [
    path("notifications/", views.notifications, name="notifications"),
    # What a page open in front of somebody asks for every so often.
    path("notifications/count", views.notification_count, name="notification_count"),
    path("notifications/left", views.notification_page_left, name="notification_page_left"),
    path("notifications/<int:pk>/open", views.open_notification, name="open_notification"),
    path("notifications/devices", views.remember_device, name="remember_device"),
    path("notifications/devices/forget", views.forget_device, name="forget_device"),
]
