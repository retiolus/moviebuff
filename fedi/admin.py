from django.contrib import admin, messages
from django.utils.translation import gettext_lazy as _
from django.utils.translation import ngettext

from .models import (
    FediActivity,
    FediActor,
    FediDelivery,
    FediDomainBlock,
    FediFarewell,
    FediFollower,
    FediFollowing,
    FediLike,
    FediRemoteState,
    FediReply,
    FediReport,
    FediServer,
    FediShare,
)


class ViewOnlyAdmin(admin.ModelAdmin):
    """Rows shown here and changed only by the service that owns them.

    Delete is refused here only: deleting a user cascades here, and its farewell tells peers.
    """

    def has_add_permission(self, request):
        return False

    def has_change_permission(self, request, obj=None):
        return False

    def has_delete_permission(self, request, obj=None):
        match = getattr(request, "resolver_match", None)
        own_page = f"{self.opts.app_label}_{self.opts.model_name}_"
        if match is None or (match.url_name or "").startswith(own_page):
            return False
        return super().has_delete_permission(request, obj)


class ToldToPeersAdmin(ViewOnlyAdmin):
    """Rows other servers hold a copy of, shown here and never changed here.

    An edit or delete here tells peers nothing, and a cascade takes rows no peer hears about.
    """


@admin.register(FediActor)
class FediActorAdmin(ToldToPeersAdmin):
    """A member's actor; an account is erased by deleting its user.

    Its farewell is signed there before the cascade takes the key; deleting the actor would not.
    """

    list_display = ("user", "actor_id", "discoverable", "created_at")
    exclude = ("private_key_pem",)


@admin.register(FediFollower)
class FediFollowerAdmin(ToldToPeersAdmin):
    list_display = ("actor", "remote_actor_id", "state", "created_at")
    list_filter = ("state",)


@admin.register(FediFollowing)
class FediFollowingAdmin(ToldToPeersAdmin):
    list_display = ("actor", "remote_actor_id", "state", "created_at")
    list_filter = ("state",)


@admin.register(FediActivity)
class FediActivityAdmin(ToldToPeersAdmin):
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


@admin.register(FediFarewell)
class FediFarewellAdmin(admin.ModelAdmin):
    """Farewells still owed to a peer: read or drop them; never edit, every field was signed."""

    list_display = (
        "actor_id",
        "inbox",
        "attempts",
        "last_attempt_at",
        "last_http_status",
        "created_at",
    )
    search_fields = ("actor_id", "inbox")
    readonly_fields = (
        "actor_id",
        "inbox",
        "body",
        "headers",
        "attempts",
        "last_attempt_at",
        "last_http_status",
        "last_error",
        "sent_at",
        "created_at",
    )

    def has_add_permission(self, request):
        return False


@admin.register(FediReply)
class FediReplyAdmin(ToldToPeersAdmin):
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
    title = _("errors")
    parameter_name = "has_errors"

    def lookups(self, request, model_admin):
        return (("yes", _("With errors")), ("no", _("No errors")))

    def queryset(self, request, queryset):
        if self.value() == "yes":
            return queryset.filter(error_count__gt=0)
        if self.value() == "no":
            return queryset.filter(error_count=0)
        return queryset


@admin.action(description=_("Refresh now"))
def refresh_now(modeladmin, request, queryset):
    from fedi.swr import revalidate_now

    picked = list(queryset.values_list("pk", flat=True))
    if not revalidate_now(picked):
        modeladmin.message_user(
            request,
            _("Nothing was asked for: the task queue did not answer. Try again in a moment."),
            level=messages.ERROR,
        )
        return
    modeladmin.message_user(
        request,
        ngettext(
            "%(count)d copy asked to be read again.",
            "%(count)d copies asked to be read again.",
            len(picked),
        )
        % {"count": len(picked)},
    )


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


class StillOpenFilter(admin.SimpleListFilter):
    title = _("status")
    parameter_name = "open"

    def lookups(self, request, model_admin):
        return (("yes", _("To deal with")), ("no", _("Resolved")))

    def queryset(self, request, queryset):
        if self.value() == "yes":
            return queryset.filter(resolved_at__isnull=True)
        if self.value() == "no":
            return queryset.filter(resolved_at__isnull=False)
        return queryset


@admin.register(FediReport)
class FediReportAdmin(ViewOnlyAdmin):
    """What members here, other servers and the public form reported, to read.

    Answered in the moderation area; nothing here changes one.
    """

    list_display = ("created_at", "origin", "category", "account", "forward", "resolved_at")
    list_filter = (StillOpenFilter, "origin", "category", "forward")
    search_fields = ("account", "comment", "sent_by", "reporter__username")


@admin.register(FediDomainBlock)
class FediDomainBlockAdmin(ViewOnlyAdmin):
    """Servers suspended, limited or refused reports from, to read.

    Changed in the moderation area, where each change is logged; nothing here changes one.
    """

    list_display = ("domain", "severity", "reject_reports", "obfuscate", "created_at")
    list_filter = ("severity", "reject_reports")
    search_fields = ("domain", "reason", "public_comment")


@admin.register(FediServer)
class FediServerAdmin(ViewOnlyAdmin):
    """Other servers as this one knows them, to read."""

    list_display = ("host", "software", "version", "last_seen_at", "delivery_paused_at")
    list_filter = ("paused_by_hand",)
    search_fields = ("host", "software")
