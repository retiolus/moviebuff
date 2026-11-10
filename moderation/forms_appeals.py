"""What a member writes to appeal a decision, and what a moderator answers."""

from django import forms
from django.utils.translation import gettext_lazy as _

from .models import APPEAL_TEXT_MAX


class AppealForm(forms.Form):
    text = forms.CharField(
        label=_("Why this decision is a mistake"),
        max_length=APPEAL_TEXT_MAX,
        strip=True,
        widget=forms.Textarea(attrs={"class": "form-control", "rows": 4}),
    )


class AnswerForm(forms.Form):
    """The answer to an appeal: free when accepting, owed when turning down."""

    ACCEPT = "accept"
    REJECT = "reject"

    action = forms.ChoiceField(choices=[(ACCEPT, _("Accept")), (REJECT, _("Turn down"))])
    answer = forms.CharField(
        label=_("What you tell them"),
        help_text=_("They read it on their account page, and in an e-mail if the server can send."),
        max_length=APPEAL_TEXT_MAX,
        required=False,
        strip=True,
        widget=forms.Textarea(attrs={"class": "form-control", "rows": 4}),
    )

    def clean(self):
        cleaned = super().clean()
        if cleaned.get("action") == self.REJECT and not cleaned.get("answer"):
            self.add_error("answer", _("Say why the decision stands."))
        return cleaned
