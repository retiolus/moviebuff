"""Forms for what a member sends into the fediverse from a page here."""

from django import forms
from django.utils.translation import gettext_lazy as _

from .models import NOTE_ID_MAX
from .services.replies import MAX_REPLY_CHARS


class ReplyForm(forms.Form):
    """One answer to one post.

    ``note_id`` names the post being answered; the service behind this refuses
    any that this server does not already hold, so a hidden field cannot be
    edited into an instruction to go and talk to somewhere else.
    """

    note_id = forms.CharField(max_length=NOTE_ID_MAX, widget=forms.HiddenInput)
    content = forms.CharField(
        label=_("Your reply"),
        max_length=MAX_REPLY_CHARS,
        strip=True,
        widget=forms.Textarea(
            attrs={
                "rows": 3,
                "class": "form-control",
                "placeholder": _("Say something back"),
            }
        ),
        error_messages={"required": _("An empty reply says nothing. Write something.")},
    )
