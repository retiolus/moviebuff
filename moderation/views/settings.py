"""This server's settings, as far as the moderation area keeps them: sign-ups, mention filter."""

from django.contrib import messages
from django.shortcuts import redirect, render
from django.utils.translation import gettext as _

from fedi.services.spam import spam_settings
from users.selectors_sign_ups import registration_mode, sign_up_settings

from ..access import staff_required
from ..forms_sign_ups import SignUpSettingsForm
from ..forms_spam import SpamSettingsForm
from ..models import Capability
from ..sections import sections_for
from ..services.sign_ups import sign_up_settings_change
from ..services.spam import SETTINGS_FIELDS, spam_settings_change

MENTIONS = "mentions"


@staff_required(Capability.MANAGE_SETTINGS)
def moderation_settings(request):
    """Two forms share the page; ``form`` in what is posted says which one was sent."""
    posted_mentions = request.method == "POST" and request.POST.get("form") == MENTIONS
    posted_sign_ups = request.method == "POST" and not posted_mentions
    saved = sign_up_settings()
    sign_ups = SignUpSettingsForm(
        request.POST if posted_sign_ups else None,
        initial={
            "mode": saved.mode,
            "reason_required": saved.reason_required,
            "closed_message": saved.closed_message,
        },
    )
    filtering = spam_settings()
    mentions = SpamSettingsForm(
        request.POST if posted_mentions else None,
        initial={name: getattr(filtering, name) for name in SETTINGS_FIELDS},
    )
    if posted_sign_ups and sign_ups.is_valid():
        changes = sign_up_settings_change(by=request.user, **sign_ups.cleaned_data)
        messages.success(request, _("Settings saved.") if changes else _("Nothing changed."))
        return redirect("moderation_settings")
    if posted_mentions and mentions.is_valid():
        changes = spam_settings_change(by=request.user, **mentions.cleaned_data)
        messages.success(request, _("Settings saved.") if changes else _("Nothing changed."))
        return redirect("moderation_settings")
    return render(
        request,
        "moderation/settings.html",
        {
            "sections": sections_for(request.user, "settings"),
            "form": sign_ups,
            "mentions_form": mentions,
            "mode": registration_mode(),
        },
        status=400 if sign_ups.errors or mentions.errors else 200,
    )
