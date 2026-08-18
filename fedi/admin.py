from django.contrib import admin

from .models import (
    FediActivity,
    FediActor,
    FediDelivery,
    FediFollower,
    FediFollowing,
    FediLike,
    FediRemoteState,
    FediReply,
    FediShare,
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
    list_display = (
        "activity",
        "follower",
        "status",
        "last_http_status",
        "retry_count",
        "next_backoff_s",
    )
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


@admin.register(FediLike)
class FediLikeAdmin(admin.ModelAdmin):
    list_display = ("parent_note_id", "ap_id", "actor_id", "created_at")
    search_fields = ("parent_note_id", "ap_id", "actor_id")


@admin.register(FediShare)
class FediShareAdmin(admin.ModelAdmin):
    list_display = ("parent_note_id", "ap_id", "actor_id", "created_at")
    search_fields = ("parent_note_id", "ap_id", "actor_id")


class HasErrorsFilter(admin.SimpleListFilter):
    title = "errors"
    parameter_name = "has_errors"

    def lookups(self, request, model_admin):
        return (("yes", "With errors"), ("no", "No errors"))

    def queryset(self, request, queryset):
        if self.value() == "yes":
            return queryset.filter(error_count__gt=0)
        if self.value() == "no":
            return queryset.filter(error_count=0)
        return queryset


@admin.action(description="Rafraîchir maintenant")
def refresh_now(modeladmin, request, queryset):
    from fedi.services.refresher import refresh_actor, refresh_reply

    count = 0
    for state in queryset:
        if state.kind == FediRemoteState.ACTOR:
            refresh_actor(state.ap_id)
        else:
            refresh_reply(state.ap_id)
        count += 1
    modeladmin.message_user(request, f"{count} états rafraîchis")


@admin.register(FediRemoteState)
class FediRemoteStateAdmin(admin.ModelAdmin):
    list_display = (
        "ap_id",
        "host",
        "kind",
        "last_checked_at",
        "last_success_at",
        "error_count",
        "next_retry_at",
    )
    list_filter = ("host", "kind", HasErrorsFilter)
    actions = [refresh_now]
