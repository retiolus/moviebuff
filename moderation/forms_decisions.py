"""What a moderator fills in to decide about a member: why, which rules, until when."""

from datetime import datetime, time

from django import forms
from django.utils import timezone
from django.utils.translation import gettext_lazy as _

from moviebuff.time_zones import server_day

from .forms_reports import RuleChoice
from .models import DECISION_REASON_MAX, DecisionKind
from .selectors import active_rules

# The decisions that can end on their own, on a day the moderator picks.
ENDING = (DecisionKind.LIMIT, DecisionKind.FREEZE)
# The decisions that cite rules: lifting a restriction does not.
CITING = (
    DecisionKind.WARN,
    DecisionKind.LIMIT,
    DecisionKind.FREEZE,
    DecisionKind.SUSPEND,
    DecisionKind.REMOVE,
    DecisionKind.REVIEW,
)


class DecisionForm(forms.Form):
    reason = forms.CharField(
        label=_("What you tell them"),
        help_text=_(
            "Optional. They read it on their account page, and in an e-mail if the server can send."
        ),
        max_length=DECISION_REASON_MAX,
        required=False,
        strip=True,
        widget=forms.Textarea(attrs={"class": "form-control", "rows": 4}),
    )
    rules = RuleChoice(
        label=_("Which rules does it break?"),
        queryset=active_rules().none(),
        required=False,
        widget=forms.CheckboxSelectMultiple(attrs={"class": "form-check-input"}),
    )
    until = forms.DateField(
        label=_("Until"),
        help_text=_("Optional. Left empty, it lasts until a moderator lifts it."),
        required=False,
        widget=forms.DateInput(attrs={"class": "form-control", "type": "date"}),
    )

    def __init__(self, *args, kind: str, **kwargs):
        super().__init__(*args, **kwargs)
        if kind in CITING:
            self.fields["rules"].queryset = active_rules()
            if not self.fields["rules"].queryset.exists():
                del self.fields["rules"]
        else:
            del self.fields["rules"]
        if kind not in ENDING:
            del self.fields["until"]

    def clean_until(self):
        day = self.cleaned_data["until"]
        if day is not None and day <= server_day():
            raise forms.ValidationError(_("Pick a day after today."))
        return day

    @property
    def ends_at(self) -> datetime | None:
        """The end the day picked stands for: the end of that day, where the server is."""
        day = self.cleaned_data.get("until")
        if day is None:
            return None
        return timezone.make_aware(
            datetime.combine(day, time(23, 59, 59)), timezone.get_default_timezone()
        )
