from django.contrib import admin, messages
from django.contrib.admin.utils import unquote
from django.contrib.auth import admin as auth_admin
from django.contrib.auth import get_user_model
from django.shortcuts import redirect
from django.utils.translation import gettext_lazy as _
from django.utils.translation import ngettext
from django_otp.plugins.otp_static.models import StaticDevice
from django_otp.plugins.otp_totp.models import TOTPDevice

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


# The devices hold the secret behind every code a member's app shows, and their
# backup codes in clear; neither is anybody's to read here. Turning a member's
# second step off is `manage.py disable_two_factor`, which the log records.
for _device in (TOTPDevice, StaticDevice):
    if admin.site.is_registered(_device):
        admin.site.unregister(_device)


class OwnAccountGuardedUserAdmin(auth_admin.UserAdmin):
    """Django's user admin, minus what it lets anybody do to their own account.

    A staff session that somebody else got hold of could otherwise set the
    account's password with neither the old one nor a code, rename it, switch it
    off or delete it — each of them shuts the owner out. The password goes
    through the site's own form, which asks for both; the rest stays as it is.
    The account is found the way the admin finds it, so no other spelling of
    the same id slips past.
    """

    own_fixed_fields = ("username", "is_active", "is_staff", "is_superuser")

    def _is_own(self, request, object_id) -> bool:
        target = self.get_object(request, unquote(str(object_id)))
        return target is not None and target.pk == request.user.pk

    def user_change_password(self, request, id, form_url=""):
        if self._is_own(request, id):
            return redirect("password_change")
        return super().user_change_password(request, id, form_url)

    def get_readonly_fields(self, request, obj=None):
        fields = tuple(super().get_readonly_fields(request, obj))
        if obj is not None and obj.pk == request.user.pk:
            return fields + self.own_fixed_fields
        return fields

    def has_delete_permission(self, request, obj=None):
        if obj is not None and obj.pk == request.user.pk:
            return False
        return super().has_delete_permission(request, obj)

    def delete_model(self, request, obj):
        erase_account(obj)

    def delete_queryset(self, request, queryset):
        for user in queryset:
            erase_account(user)


# Imported first so that its registration of the user model is already made
# when it is replaced here: autodiscovery reaches this app before django.contrib.auth.
if admin.site.is_registered(get_user_model()):
    admin.site.unregister(get_user_model())
admin.site.register(get_user_model(), OwnAccountGuardedUserAdmin)
