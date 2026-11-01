from django import forms
from django.core.validators import MaxValueValidator
from django.utils.translation import gettext_lazy as _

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

    The permissions offered are the ones ``by`` holds; the others a role carries
    are shown by the page and kept by the service whatever this form sends.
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
