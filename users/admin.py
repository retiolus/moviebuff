from django.contrib import admin, messages
from django.contrib.auth import admin as auth_admin
from django.contrib.auth import get_user_model
from django.utils.translation import gettext_lazy as _
from django.utils.translation import ngettext

from .models import SignUpRequest, UserProfile
from .services import NameTaken, accept, erase_account, turn_down


@admin.register(UserProfile)
class UserProfileAdmin(admin.ModelAdmin):
    list_display = (
        "user",
        "fedi_enabled",
        "fedi_discoverable",
        "fedi_watchlist",
        "fedi_watched",
        "fedi_rating_review",
    )
    list_filter = (
        "fedi_enabled",
        "fedi_discoverable",
        "fedi_watchlist",
        "fedi_watched",
        "fedi_rating_review",
    )


@admin.action(description=_("Accept"), permissions=["change"])
def accept_sign_ups(modeladmin, request, queryset):
    made = 0
    for asked in queryset:
        try:
            member = accept(asked)
        except NameTaken:
            modeladmin.message_user(
                request,
                _("%(name)s is taken now: that request was left as it is.") % {"name": asked},
                level=messages.WARNING,
            )
            continue
        made += member is not None
    modeladmin.message_user(
        request,
        ngettext("%(count)d account made.", "%(count)d accounts made.", made) % {"count": made},
    )


@admin.action(description=_("Turn down"), permissions=["delete"])
def turn_down_sign_ups(modeladmin, request, queryset):
    count = 0
    for asked in queryset:
        turn_down(asked)
        count += 1
    modeladmin.message_user(
        request,
        ngettext("%(count)d request turned down.", "%(count)d requests turned down.", count)
        % {"count": count},
    )


@admin.register(SignUpRequest)
class SignUpRequestAdmin(admin.ModelAdmin):
    """Sign-ups waiting for a moderator, on a server that approves them.

    Answered only by the two actions: an account is made by accepting, never
    typed in here, and the password is nobody's to read.
    """

    list_display = ("username", "email", "note", "created_at")
    search_fields = ("username", "email", "note")
    readonly_fields = ("username", "email", "note", "created_at")
    exclude = ("password",)
    actions = [accept_sign_ups, turn_down_sign_ups]

    def has_add_permission(self, request):
        return False


class ErasingUserAdmin(auth_admin.UserAdmin):
    """Django's user admin, deleting an account the way the rest of the site does.

    ``erase_account`` holds the member's lists first: a list published while the
    deletion runs would otherwise roll the whole deletion back.
    """

    def delete_model(self, request, obj):
        erase_account(obj)

    def delete_queryset(self, request, queryset):
        for user in queryset:
            erase_account(user)


# Imported first so that its registration of the user model is already made
# when it is replaced here: autodiscovery reaches this app before django.contrib.auth.
if admin.site.is_registered(get_user_model()):
    admin.site.unregister(get_user_model())
admin.site.register(get_user_model(), ErasingUserAdmin)
