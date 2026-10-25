import re

from django import forms
from django.contrib.auth.forms import AuthenticationForm, UserCreationForm
from django.contrib.auth.models import User
from django.utils.translation import gettext_lazy as _

from fedi.models import FediInstanceActor

from .models import SIGN_UP_NOTE_MAX, SignUpRequest, UserProfile
from .selectors import waiting

# What a Gravatar name may be made of. The value is pasted straight into the
# path of the address the picture is fetched from, so a slash or a pair of dots
# in it aims that fetch somewhere else on their host.
GRAVATAR_SLUG = re.compile(r"[A-Za-z0-9._-]+")


class ProfileForm(forms.ModelForm):
    """The parts of a profile a member writes, and every server they reach reads."""

    class Meta:
        model = UserProfile
        fields = ("display_name", "summary", "website", "gravatar_slug")
        labels = {
            "display_name": _("Display name"),
            "summary": _("Bio"),
            "website": _("Website"),
            "gravatar_slug": _("Gravatar name"),
        }
        help_texts = {
            "display_name": _("Shown instead of your handle. Leave it empty to go by your handle."),
            "summary": _(
                "A few words about you, shown on your profile here and on every"
                " server that reads it."
            ),
            "website": _(
                "One link, shown on your profile. A site that links back to you"
                " can be verified from it."
            ),
            "gravatar_slug": _(
                "The name in your Gravatar address, which is where your picture is fetched from."
            ),
        }
        widgets = {
            "display_name": forms.TextInput(attrs={"class": "form-control"}),
            "summary": forms.Textarea(attrs={"class": "form-control", "rows": 3}),
            "website": forms.URLInput(attrs={"class": "form-control", "placeholder": "https://"}),
            "gravatar_slug": forms.TextInput(attrs={"class": "form-control"}),
        }

    def clean_gravatar_slug(self):
        slug = (self.cleaned_data["gravatar_slug"] or "").strip()
        if not slug:
            # The empty string is what every row that never had one holds, and
            # since the column stopped taking NULL it is the only spelling of
            # empty there is. Clearing the field has to land on that one.
            return ""
        if not GRAVATAR_SLUG.fullmatch(slug):
            raise forms.ValidationError(
                _("A Gravatar name is made of letters, digits, dots, dashes and underscores.")
            )
        return slug

    def clean_display_name(self):
        # A name padded with spaces is a different name to every comparison and
        # the same one to every reader, which would tell followers a profile
        # changed each time it was saved.
        return self.cleaned_data["display_name"].strip()

    def clean_summary(self):
        return self.cleaned_data["summary"].strip()


class DefaultVisibilityForm(forms.ModelForm):
    """Who may read a member's entries when they say nothing else, chosen in the privacy panel."""

    class Meta:
        model = UserProfile
        fields = ("default_visibility",)


class RegisterForm(UserCreationForm):
    # Labelled here because the placeholder below is read off the label, and a
    # field declared without one has none yet: it said "None".
    email = forms.EmailField(label=_("Email"), required=True)
    note = forms.CharField(
        label=_("Why do you want to join?"),
        help_text=_("A moderator reads this before accepting your account."),
        max_length=SIGN_UP_NOTE_MAX,
        required=False,
        widget=forms.Textarea(attrs={"rows": 3}),
    )

    # Django's own, which reads the name through UsernameField: normalised to
    # NFKC, so a name spelled in other characters cannot sit beside the same one.
    class Meta(UserCreationForm.Meta):
        model = User
        fields = ["username", "email", "password1", "password2"]

    def clean_username(self):
        username = super().clean_username()
        # The server's own actor answers to this name in WebFinger (see
        # fedi.models.FediInstanceActor): a member holding it would be found as
        # the server, and the server as them — however it is spelled.
        spelled = (username or "").casefold()
        # A name somebody has asked for and is waiting on is not free either.
        taken = spelled == FediInstanceActor.username() or (
            username and SignUpRequest.objects.filter(username__iexact=username).exists()
        )
        if username and taken:
            raise forms.ValidationError(
                User._meta.get_field("username").error_messages["unique"], code="unique"
            )
        return username

    def __init__(self, *args, asks_why: bool = False, **kwargs):
        """``asks_why`` on a server where a moderator accepts each account."""
        super().__init__(*args, **kwargs)
        if not asks_why:
            del self.fields["note"]
        # Apply Bootstrap classes to widgets
        for field in self.fields.values():
            css = field.widget.attrs.get("class", "")
            field.widget.attrs["class"] = (css + " form-control").strip()
            # Provide sensible placeholders
            if not field.widget.attrs.get("placeholder"):
                field.widget.attrs["placeholder"] = field.label


class LoginForm(AuthenticationForm):
    def clean(self):
        try:
            return super().clean()
        except forms.ValidationError:
            # Only with the right password: a stranger typing the name learns
            # nothing they would not learn from a wrong one.
            if waiting(self.cleaned_data.get("username"), self.cleaned_data.get("password")):
                raise forms.ValidationError(
                    _("Your account is waiting for a moderator to accept it."), code="waiting"
                ) from None
            raise

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        # Apply Bootstrap classes to widgets
        for field in self.fields.values():
            css = field.widget.attrs.get("class", "")
            field.widget.attrs["class"] = (css + " form-control").strip()
            if not field.widget.attrs.get("placeholder"):
                field.widget.attrs["placeholder"] = field.label
