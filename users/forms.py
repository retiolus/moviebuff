from django import forms
from django.contrib.auth.models import User
from django.contrib.auth.forms import UserCreationForm, AuthenticationForm
from django.utils.translation import gettext_lazy as _

from .models import UserProfile


class ProfileForm(forms.ModelForm):
    """The parts of a profile a member writes, and every server they reach reads."""

    class Meta:
        model = UserProfile
        fields = ("display_name", "summary", "website")
        labels = {
            "display_name": _("Display name"),
            "summary": _("Bio"),
            "website": _("Website"),
        }
        help_texts = {
            "display_name": _("Shown instead of your handle. Leave it empty to go by your handle."),
            "summary": _("A few words about you, shown on your profile here and on every server that reads it."),
            "website": _("One link, shown on your profile. A site that links back to you can be verified from it."),
        }
        widgets = {
            "display_name": forms.TextInput(attrs={"class": "form-control"}),
            "summary": forms.Textarea(attrs={"class": "form-control", "rows": 3}),
            "website": forms.URLInput(
                attrs={"class": "form-control", "placeholder": "https://"}
            ),
        }

    def clean_display_name(self):
        # A name padded with spaces is a different name to every comparison and
        # the same one to every reader, which would tell followers a profile
        # changed each time it was saved.
        return self.cleaned_data["display_name"].strip()

    def clean_summary(self):
        return self.cleaned_data["summary"].strip()


class RegisterForm(UserCreationForm):
    email = forms.EmailField(required=True)

    class Meta:
        model = User
        fields = ["username", "email", "password1", "password2"]

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        # Apply Bootstrap classes to widgets
        for name, field in self.fields.items():
            css = field.widget.attrs.get("class", "")
            field.widget.attrs["class"] = (css + " form-control").strip()
            # Provide sensible placeholders
            if not field.widget.attrs.get("placeholder"):
                field.widget.attrs["placeholder"] = field.label


class LoginForm(AuthenticationForm):
    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        # Apply Bootstrap classes to widgets
        for name, field in self.fields.items():
            css = field.widget.attrs.get("class", "")
            field.widget.attrs["class"] = (css + " form-control").strip()
            if not field.widget.attrs.get("placeholder"):
                field.widget.attrs["placeholder"] = field.label
