from django.contrib import admin

from .models import InboxEvent, MediaServerConnection


@admin.register(MediaServerConnection)
class MediaServerConnectionAdmin(admin.ModelAdmin):
    # No secret column, and no secret field: it authenticates every event this
    # connection sends, and an admin page is not a place to leave one lying. The
    # secret keeps itself off this page by being uneditable; the member's own API
    # key, the Quick Connect secret and the plugin's bind code have to be named,
    # because each sits on the row for the moments it takes to be spent — the key
    # until a queued backfill runs, the secret until the member approves and it
    # is traded for a token, the bind code until their server trades it for the
    # hook address — and a change form draws every editable column into an
    # input. Excluded rather than made read-only, since a read-only field is
    # still rendered — printing the value in the page instead of typing it in.
    exclude = ("pull_token", "pull_secret", "bind_code")
    list_display = ("id", "user", "service", "label", "remote_user_name", "last_event_at")
    list_filter = ("service", "record_plays", "record_marks", "record_ratings")
    search_fields = ("user__username", "label", "remote_user_id", "remote_user_name")
    # The rest of the armed state is the worker's to write and nobody's to type:
    # an address edited by hand here is an address this server would dial on a
    # member's behalf, a stamp cleared by hand is a fetch the panel stops saying
    # anything about while it is still running, and a code saved back from a form
    # opened before it was spent is a spent code made live again.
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
    # A busy connection holds thousands of these; drawing the parent as a select
    # would fetch every connection on the server once per page.
    raw_id_fields = ("connection",)
    # The payload is a member's viewing, kept only so a failure can be read back.
    # Nothing here should be able to rewrite what a server claimed to have said.
    readonly_fields = ("body", "headers", "created_at", "updated_at")
