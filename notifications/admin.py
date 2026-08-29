from django.contrib import admin

from .models import Notification


@admin.register(Notification)
class NotificationAdmin(admin.ModelAdmin):
    list_display = ("recipient", "kind", "actor_handle", "subject_text", "created_at")
    list_filter = ("kind",)
    search_fields = ("recipient__username", "actor_id", "actor_handle", "object_id")
    readonly_fields = ("created_at",)
