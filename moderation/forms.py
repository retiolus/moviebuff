from django import forms
from django.core.validators import MaxValueValidator
from django.utils import timezone
from django.utils.translation import gettext_lazy as _

from moviebuff.sensitive import Category, Treatment

from .access import capabilities_of, position_of
from .models import HIGHEST_POSITION, LOWEST_POSITION, ROLE_NAME_MAX_LENGTH, Capability
from .selectors import member_named

# Where a new role starts from, so the two roles nearly every server wants are a
# click away and are named in the language of whoever makes them.
PRESETS = {
    "moderator": {
        "name": _("Moderator"),
        "position": 10,
        "permissions": [
            Capability.VIEW_DASHBOARD,
            Capability.VIEW_AUDIT_LOG,
            Capability.MANAGE_REPORTS,
            Capability.MANAGE_USERS,
            Capability.MANAGE_APPEALS,
            Capability.MANAGE_SIGN_UPS,
            Capability.MANAGE_TAXONOMIES,
        ],
    },
    "admin": {
        "name": _("Admin"),
        "position": 100,
        "permissions": [Capability.ADMINISTRATOR],
    },
}


def presets_for(by) -> dict:
    """Return the presets ``by`` could make as they stand: below their rank, within their hold."""
    held = capabilities_of(by)
    ceiling = position_of(by)
    return {
        key: preset
        for key, preset in PRESETS.items()
        if preset["position"] < ceiling and set(preset["permissions"]) <= held
    }


class RoleForm(forms.Form):
    """A role's name, rank and permissions, as far as ``by`` may set them.

    Only ``by``'s own permissions are offered; the role's others are kept by the service.
    """

    name = forms.CharField(
        label=_("Name"),
        max_length=ROLE_NAME_MAX_LENGTH,
        widget=forms.TextInput(attrs={"class": "form-control"}),
    )
    position = forms.IntegerField(
        label=_("Rank"),
        min_value=LOWEST_POSITION,
        widget=forms.NumberInput(attrs={"class": "form-control"}),
    )
    permissions = forms.MultipleChoiceField(
        label=_("Permissions"),
        required=False,
        widget=forms.CheckboxSelectMultiple(attrs={"class": "form-check-input"}),
    )

    def __init__(self, *args, by, **kwargs):
        super().__init__(*args, **kwargs)
        held = capabilities_of(by)
        self.fields["permissions"].choices = [
            (value, label) for value, label in Capability.choices if value in held
        ]
        ceiling = min(position_of(by) - 1, HIGHEST_POSITION)
        self.fields["position"].max_value = ceiling
        self.fields["position"].widget.attrs["max"] = ceiling
        self.fields["position"].validators.append(MaxValueValidator(ceiling))
        self.fields["position"].help_text = _(
            "From %(low)d to %(high)d. A higher rank outranks a lower one, and you can "
            "only manage the roles ranked below your own."
        ) % {"low": LOWEST_POSITION, "high": ceiling}


class GrantForm(forms.Form):
    username = forms.CharField(
        label=_("Member"),
        max_length=150,
        help_text=_("A member of this server. A role they already hold is replaced."),
        widget=forms.TextInput(
            attrs={"class": "form-control", "autocomplete": "off", "placeholder": "@name"}
        ),
    )

    def clean_username(self):
        member = member_named(self.cleaned_data["username"])
        if member is None:
            raise forms.ValidationError(_("Nobody on this server goes by that name."))
        return member


def _text(label, *, max_length=None, rows=None, help_text="") -> forms.CharField:
    widget = (
        forms.Textarea(attrs={"class": "form-control", "rows": rows})
        if rows
        else forms.TextInput(attrs={"class": "form-control"})
    )
    return forms.CharField(
        label=label, max_length=max_length, required=False, widget=widget, help_text=help_text
    )


class RuleForm(forms.Form):
    text = forms.CharField(
        label=_("Rule"), max_length=300, widget=forms.TextInput(attrs={"class": "form-control"})
    )
    hint = _text(
        _("What it means"),
        max_length=1000,
        rows=2,
        help_text=_("Optional. Shown under the rule on the About page."),
    )


class InstanceForm(forms.Form):
    description = _text(_("About this server"), rows=4)
    contact_email = forms.EmailField(
        label=_("Contact address"),
        required=False,
        widget=forms.EmailInput(attrs={"class": "form-control"}),
        help_text=_(
            "Where members and anyone else can write, reports of illegal content included."
        ),
    )
    authorities_email = forms.EmailField(
        label=_("Address for the authorities"),
        required=False,
        widget=forms.EmailInput(attrs={"class": "form-control"}),
        help_text=_("Where the authorities write. Leave empty to use the contact address."),
    )
    contact_username = _text(
        _("Account to contact here"),
        max_length=150,
        help_text=_("A member of this server, without the @. Optional."),
    )
    publisher = _text(
        _("Publisher"),
        rows=3,
        help_text=_(
            "Name, address and phone of whoever publishes this server. A private person "
            "may leave it empty and name the host only."
        ),
    )
    publication_director = _text(_("Director of publication"), max_length=200)
    host = _text(
        _("Host"),
        rows=3,
        help_text=_("Name, address and phone of the company or person hosting the server."),
    )
    terms = _text(_("Terms of service"), rows=10)
    privacy = _text(_("Privacy policy"), rows=14)


DATETIME_INPUT = "%Y-%m-%dT%H:%M"


def _when(label, *, required, help_text="") -> forms.DateTimeField:
    return forms.DateTimeField(
        label=label,
        required=required,
        input_formats=[DATETIME_INPUT],
        help_text=help_text,
        widget=forms.DateTimeInput(
            attrs={"class": "form-control", "type": "datetime-local"}, format=DATETIME_INPUT
        ),
    )


class AnnouncementForm(forms.Form):
    text = forms.CharField(
        label=_("Announcement"),
        max_length=1000,
        widget=forms.Textarea(attrs={"class": "form-control", "rows": 3}),
    )
    starts_at = _when(_("Shown from"), required=True)
    ends_at = _when(_("Shown until"), required=False)

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        zone = timezone.get_current_timezone_name()
        self.fields["starts_at"].help_text = _("In your time zone, %(zone)s.") % {"zone": zone}
        self.fields["ends_at"].help_text = _(
            "In your time zone, %(zone)s. Empty: until it is ended."
        ) % {"zone": zone}

    def clean(self):
        cleaned = super().clean()
        starts, ends = cleaned.get("starts_at"), cleaned.get("ends_at")
        if starts and ends and ends < starts:
            self.add_error("ends_at", _("It can't end before it starts."))
        return cleaned


class SensitiveTitlesForm(forms.Form):
    """How this server treats each kind of sensitive title, a field per kind."""

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        for kind in Category:
            self.fields[kind.value] = forms.ChoiceField(
                label=kind.label,
                choices=Treatment.choices,
                widget=forms.Select(attrs={"class": "form-select form-select-sm"}),
            )
