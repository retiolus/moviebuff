from django.contrib import admin, messages
from django.utils.translation import gettext_lazy as _
from django.utils.translation import ngettext

from .forms import DomainBlockForm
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
    FediShare,
)


class ToldToPeersAdmin(admin.ModelAdmin):
    """Rows other servers hold a copy of, shown here and never changed here.

    What a peer believes about these — that a follow stands, that a post says
    what it says, that an account exists under this key — changes only when an
    activity tells it so. A row edited or deleted in the admin tells it nothing:
    the follow it still counts, the post it still serves and the answers it
    still threads are the ones that were, and a cascade from here takes rows
    with it that no peer ever hears about. The services that change them send
    the activity that goes with the change.

    Deleting is refused on this panel's own pages only. The admin asks every
    panel a cascade reaches whether it may delete, so a blanket refusal here
    would also refuse deleting a user — the one deletion that does tell peers,
    by a farewell signed before the cascade takes the key.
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


@admin.register(FediActor)
class FediActorAdmin(ToldToPeersAdmin):
    """A member's actor; an account is erased by deleting its user.

    That is where the farewell is signed, before the cascade takes the key —
    deleting the actor itself would leave the account behind, and the next save
    of its profile would mint a new key under the same address.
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
    """The one queue here whose rows belong to nobody: read them, or drop them.

    A farewell outlives the account it is about, so it is the only trace left of
    a delivery still owed to a peer — and nothing else on this server can show
    that one is stuck. Editing is not offered because every field is part of what
    was signed, and there is no key left to sign a changed one with.
    """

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


@admin.action(description=_("Mark as resolved"), permissions=["change"])
def mark_resolved(modeladmin, request, queryset):
    from fedi.services.reports import resolve

    count = resolve(queryset, by=request.user)
    modeladmin.message_user(
        request,
        ngettext("%(count)d report resolved.", "%(count)d reports resolved.", count)
        % {"count": count},
    )


@admin.register(FediReport)
class FediReportAdmin(admin.ModelAdmin):
    """The moderators' queue: what members here and other servers reported.

    Read-only but for the one decision a moderator records here, that a report
    was dealt with. What is done about the account is done where it lives.
    """

    list_display = ("created_at", "account", "reporter", "sent_by", "forwarded", "resolved_at")
    list_filter = (StillOpenFilter, "forwarded")
    search_fields = ("account", "comment", "sent_by", "reporter__username")
    readonly_fields = (
        "reporter",
        "sent_by",
        "account",
        "posts",
        "comment",
        "ap_id",
        "forwarded",
        "created_at",
        "resolved_at",
        "resolved_by",
    )
    actions = [mark_resolved]

    def has_add_permission(self, request):
        return False


@admin.register(FediDomainBlock)
class FediDomainBlockAdmin(admin.ModelAdmin):
    """Servers suspended or limited.

    Saving and deleting go through the service, which cuts the follows a
    suspension ends and has every reader read the new list at once.
    """

    form = DomainBlockForm
    list_display = ("domain", "severity", "created_at")
    list_filter = ("severity",)
    search_fields = ("domain", "reason")

    def save_model(self, request, obj, form, change):
        from fedi.services.domains import block_domain, unblock_domain

        if change and "domain" in form.changed_data:
            unblock_domain(form.initial["domain"])
        saved = block_domain(domain=obj.domain, severity=obj.severity, reason=obj.reason)
        obj.pk = saved.pk

    def delete_model(self, request, obj):
        from fedi.services.domains import unblock_domain

        unblock_domain(obj.domain)

    def delete_queryset(self, request, queryset):
        from fedi.services.domains import unblock_domain

        for block in queryset:
            unblock_domain(block.domain)
