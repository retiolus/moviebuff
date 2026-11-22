from django.contrib import admin

from .models import InboxEvent, MediaServerConnection


@admin.register(MediaServerConnection)
class MediaServerConnectionAdmin(admin.ModelAdmin):
    # Secrets are excluded, not read-only: a read-only field still prints its value.
    exclude = ("pull_token", "pull_secret", "bind_code")
    list_display = ("id", "user", "service", "label", "remote_user_name", "last_event_at")
    list_filter = ("service", "record_plays", "record_marks", "record_ratings")
    search_fields = ("user__username", "label", "remote_user_id", "remote_user_name")
    # The armed state is the worker's: an address edited here would be dialled on a member's behalf,
    # and a code saved back from an old form is a spent code made live.
    readonly_fields = (
        "remote_user_id",
        "pull_url",
        "pull_user_id",
        "pull_started_at",
        "pull_error",
        "pull_code",
        "pull_code_at",
        "bind_code_at",
        "created_at",
        "updated_at",
    )


@admin.register(InboxEvent)
class InboxEventAdmin(admin.ModelAdmin):
    list_display = ("id", "connection", "status", "summary", "outcome", "created_at")
    list_filter = ("status",)
    search_fields = ("summary", "outcome")
    # A connection holds thousands of events: a select for the parent would fetch every connection
    # per page.
    raw_id_fields = ("connection",)
    # The payload is a member's viewing: nothing here may rewrite what a server claimed.
    readonly_fields = ("body", "headers", "created_at", "updated_at")
