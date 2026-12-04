"""This server's settings, as far as the moderation area keeps them: sign-ups, mentions, titles."""

from django.contrib import messages
from django.shortcuts import redirect, render
from django.utils.translation import gettext as _

from fedi.services.spam import spam_settings
from moviebuff.sensitive_titles import server_treatments
from users.selectors_sign_ups import registration_mode, sign_up_settings

from ..access import staff_required
from ..forms import SensitiveTitlesForm
from ..forms_sign_ups import SignUpSettingsForm
from ..forms_spam import SpamSettingsForm
from ..models import Capability
from ..sections import sections_for
from ..services.catalogue import sensitive_titles_change
from ..services.sign_ups import sign_up_settings_change
from ..services.spam import SETTINGS_FIELDS, spam_settings_change

MENTIONS = "mentions"
TITLES = "titles"


@staff_required(Capability.MANAGE_SETTINGS)
def moderation_settings(request):
    """Three forms share the page; ``form`` in what is posted says which one was sent."""
    sent = request.POST.get("form") if request.method == "POST" else None
    posted_mentions = sent == MENTIONS
    posted_titles = sent == TITLES
    posted_sign_ups = request.method == "POST" and sent not in (MENTIONS, TITLES)
    saved = sign_up_settings()
    sign_ups = SignUpSettingsForm(
        request.POST if posted_sign_ups else None,
        initial={
            "mode": saved.mode,
            "reason_required": saved.reason_required,
            "closed_message": saved.closed_message,
            "guest_recaps": saved.guest_recaps,
            "guest_imports_per_address": saved.guest_imports_per_address,
            "guest_imports_per_day": saved.guest_imports_per_day,
            "guest_titles": saved.guest_titles,
        },
    )
    filtering = spam_settings()
    mentions = SpamSettingsForm(
        request.POST if posted_mentions else None,
        initial={name: getattr(filtering, name) for name in SETTINGS_FIELDS},
    )
    titles = SensitiveTitlesForm(
        request.POST if posted_titles else None, initial=server_treatments()
    )
    if posted_sign_ups and sign_ups.is_valid():
        changes = sign_up_settings_change(by=request.user, **sign_ups.cleaned_data)
        messages.success(request, _("Settings saved.") if changes else _("Nothing changed."))
        return redirect("moderation_settings")
    if posted_mentions and mentions.is_valid():
        changes = spam_settings_change(by=request.user, **mentions.cleaned_data)
        messages.success(request, _("Settings saved.") if changes else _("Nothing changed."))
        return redirect("moderation_settings")
    if posted_titles and titles.is_valid():
        changes = sensitive_titles_change(by=request.user, treatments=titles.cleaned_data)
        messages.success(request, _("Settings saved.") if changes else _("Nothing changed."))
        return redirect("moderation_settings")
    return render(
        request,
        "moderation/settings.html",
        {
            "sections": sections_for(request.user, "settings"),
            "form": sign_ups,
            "mentions_form": mentions,
            "titles_form": titles,
            "mode": registration_mode(),
        },
        status=400 if sign_ups.errors or mentions.errors or titles.errors else 200,
    )
