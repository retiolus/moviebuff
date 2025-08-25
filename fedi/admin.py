from django.contrib import admin

from .models import (
    FediActor,
    FediFollower,
    FediFollowing,
    FediActivity,
    FediDelivery,
    FediReply,
)


@admin.register(FediActor)
class FediActorAdmin(admin.ModelAdmin):
    list_display = ("user", "actor_id", "discoverable", "created_at")


@admin.register(FediFollower)
class FediFollowerAdmin(admin.ModelAdmin):
    list_display = ("actor", "remote_actor_id", "state", "created_at")
    list_filter = ("state",)


@admin.register(FediFollowing)
class FediFollowingAdmin(admin.ModelAdmin):
    list_display = ("actor", "remote_actor_id", "state", "created_at")
    list_filter = ("state",)


@admin.register(FediActivity)
class FediActivityAdmin(admin.ModelAdmin):
    list_display = ("actor", "ap_id", "type", "created_at")


@admin.register(FediDelivery)
class FediDeliveryAdmin(admin.ModelAdmin):
    list_display = ("activity", "follower", "status", "last_http_status", "retry_count")
    list_filter = ("status",)


@admin.register(FediReply)
class FediReplyAdmin(admin.ModelAdmin):
    list_display = (
        "parent_note_id",
        "ap_id",
        "author_actor_id",
        "published",
        "updated_remote",
        "edit_count",
        "deleted_at",
    )
    list_filter = ("published", "updated_remote", "deleted_at")
    search_fields = ("parent_note_id", "ap_id", "author_actor_id")

