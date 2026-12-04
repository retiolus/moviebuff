"""The forms of the sign-ups, invitations and settings pages."""

from datetime import timedelta

from django import forms
from django.conf import settings
from django.utils.translation import gettext_lazy as _

from fedi.forms import HOST_NAME
from users.models import CLOSED_MESSAGE_MAX, REFUSAL_REASON_MAX, RegistrationMode
from users.selectors_sign_ups import domain_spelling

# How many requests one answer may cover: a page of the queue.
ANSWER_MAX = 50


class AnswerForm(forms.Form):
    """Accept or turn down the requests ticked, saying why to those turned down."""

    ACCEPT = "accept"
    REFUSE = "refuse"
    DROP = "drop"

    ids = forms.TypedMultipleChoiceField(coerce=int, choices=())
    action = forms.ChoiceField(
        choices=[(ACCEPT, _("Accept")), (REFUSE, _("Turn down")), (DROP, _("Delete"))]
    )
    reason = forms.CharField(
        label=_("Why, for the applicant"),
        help_text=_("Optional. Sent to whoever is turned down, and shown when they sign in."),
        max_length=REFUSAL_REASON_MAX,
        required=False,
        widget=forms.Textarea(attrs={"rows": 2}),
    )

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        # Whatever the page showed: the services leave out what is not waiting.
        posted = self.data.getlist("ids") if hasattr(self.data, "getlist") else []
        self.fields["ids"].choices = [(value, value) for value in posted if value.isdecimal()]

    def clean_ids(self):
        ids = self.cleaned_data["ids"]
        if not ids:
            raise forms.ValidationError(_("Tick at least one request."), code="none")
        if len(ids) > ANSWER_MAX:
            raise forms.ValidationError(
                _("Answer at most %(count)d requests at once.") % {"count": ANSWER_MAX},
                code="too_many",
            )
        return ids


class EmailDomainForm(forms.Form):
    domain = forms.CharField(
        label=_("Provider"),
        help_text=_("Its domain, such as example.com. The domains under it are blocked too."),
        max_length=253,
        widget=forms.TextInput(attrs={"class": "form-control", "autocomplete": "off"}),
    )

    def clean_domain(self):
        typed = self.cleaned_data["domain"].replace("\x00", "")
        domain = domain_spelling(typed.rpartition("@")[2])
        if not HOST_NAME.fullmatch(domain):
            raise forms.ValidationError(_("That is not a domain name."), code="invalid")
        return domain


# What an invitation may last, as Mastodon offers it.
EXPIRY_CHOICES = [
    ("1800", _("30 minutes")),
    ("3600", _("1 hour")),
    ("21600", _("6 hours")),
    ("43200", _("12 hours")),
    ("86400", _("1 day")),
    ("604800", _("1 week")),
    ("", _("Never")),
]
USES_CHOICES = [
    ("1", "1"),
    ("5", "5"),
    ("10", "10"),
    ("25", "25"),
    ("50", "50"),
    ("100", "100"),
    ("", _("No limit")),
]


class InviteForm(forms.Form):
    expires_in = forms.TypedChoiceField(
        label=_("Expires after"),
        choices=EXPIRY_CHOICES,
        coerce=lambda seconds: timedelta(seconds=int(seconds)),
        empty_value=None,
        initial="604800",
        required=False,
        widget=forms.Select(attrs={"class": "form-select"}),
    )
    max_uses = forms.TypedChoiceField(
        label=_("How many accounts it may make"),
        choices=USES_CHOICES,
        coerce=int,
        empty_value=None,
        initial="1",
        required=False,
        widget=forms.Select(attrs={"class": "form-select"}),
    )


class SignUpSettingsForm(forms.Form):
    mode = forms.ChoiceField(
        label=_("Who can sign up"),
        required=False,
        widget=forms.Select(attrs={"class": "form-select"}),
    )
    reason_required = forms.BooleanField(
        label=_("Ask applicants why they want to join"),
        help_text=_("Only when a moderator accepts each account."),
        required=False,
        widget=forms.CheckboxInput(attrs={"class": "form-check-input"}),
    )
    closed_message = forms.CharField(
        label=_("Message while sign-ups are closed"),
        help_text=_("Shown on the sign-up page. Write it in this server's language."),
        max_length=CLOSED_MESSAGE_MAX,
        required=False,
        widget=forms.Textarea(attrs={"class": "form-control", "rows": 3}),
    )
    guest_recaps = forms.BooleanField(
        label=_("Let visitors import their history and see their recap before signing up"),
        help_text=_("Their titles are looked up on TMDB with this server's key."),
        required=False,
        widget=forms.CheckboxInput(attrs={"class": "form-check-input"}),
    )
    guest_imports_per_address = forms.IntegerField(
        required=False,
        label=_("Imports per day from one address"),
        min_value=1,
        max_value=1000,
        widget=forms.NumberInput(attrs={"class": "form-control"}),
    )
    guest_imports_per_day = forms.IntegerField(
        required=False,
        label=_("Imports per day from everybody"),
        min_value=1,
        max_value=100000,
        widget=forms.NumberInput(attrs={"class": "form-control"}),
    )
    guest_titles = forms.IntegerField(
        required=False,
        label=_("Titles read per import"),
        help_text=_("The latest seen. A member's own imports have no such limit."),
        min_value=1,
        max_value=100000,
        widget=forms.NumberInput(attrs={"class": "form-control"}),
    )

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        modes = dict(RegistrationMode.choices)
        default = modes.get(settings.REGISTRATION_MODE, settings.REGISTRATION_MODE)
        self.fields["mode"].choices = [
            ("", _("As the server's configuration says (%(mode)s)") % {"mode": default}),
            *RegistrationMode.choices,
        ]
