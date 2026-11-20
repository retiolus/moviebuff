"""The forms about an account of another server: how far to keep it, a post of it removed."""

from django import forms
from django.utils.translation import gettext_lazy as _

from fedi.models import FediAccountBlock

from .models import REPORT_NOTE_MAX


def _moderators_note() -> forms.CharField:
    return forms.CharField(
        label=_("Note for the moderators"),
        help_text=_("Optional. Nobody else is shown it."),
        max_length=REPORT_NOTE_MAX,
        required=False,
        strip=True,
        widget=forms.Textarea(attrs={"class": "form-control", "rows": 3}),
    )


class AccountBlockForm(forms.Form):
    severity = forms.ChoiceField(
        label=_("What to do"),
        choices=[
            (
                FediAccountBlock.Severity.LIMIT,
                _("Limit: kept off the feeds of strangers, its follows become requests"),
            ),
            (
                FediAccountBlock.Severity.SUSPEND,
                _("Suspend: nothing comes in from it or goes out to it, its follows are cut"),
            ),
        ],
        widget=forms.RadioSelect(attrs={"class": "form-check-input"}),
    )
    reason = _moderators_note()


class PostRemoveForm(forms.Form):
    note = _moderators_note()
