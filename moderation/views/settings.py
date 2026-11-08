"""This server's settings, as far as the moderation area keeps them: how people sign up."""

from django.contrib import messages
from django.shortcuts import redirect, render
from django.utils.translation import gettext as _

from users.selectors_sign_ups import registration_mode, sign_up_settings

from ..access import staff_required
from ..forms_sign_ups import SignUpSettingsForm
from ..models import Capability
from ..sections import sections_for
from ..services.sign_ups import sign_up_settings_change


@staff_required(Capability.MANAGE_SETTINGS)
def moderation_settings(request):
    saved = sign_up_settings()
    form = SignUpSettingsForm(
        request.POST or None,
        initial={
            "mode": saved.mode,
            "reason_required": saved.reason_required,
            "closed_message": saved.closed_message,
        },
    )
    if request.method == "POST" and form.is_valid():
        changes = sign_up_settings_change(by=request.user, **form.cleaned_data)
        messages.success(request, _("Settings saved.") if changes else _("Nothing changed."))
        return redirect("moderation_settings")
    return render(
        request,
        "moderation/settings.html",
        {
            "sections": sections_for(request.user, "settings"),
            "form": form,
            "mode": registration_mode(),
        },
        status=400 if form.errors else 200,
    )
