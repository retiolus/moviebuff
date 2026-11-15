import re

from django import forms
from django.contrib.auth import password_validation
from django.contrib.auth.forms import (
    AuthenticationForm,
    PasswordChangeForm,
    UserCreationForm,
    UsernameField,
)
from django.contrib.auth.models import User
from django.core.validators import RegexValidator
from django.utils import timezone
from django.utils.formats import date_format
from django.utils.translation import gettext_lazy as _
from django.utils.translation import ngettext

from fedi.models import FediInstanceActor

from .models import SIGN_UP_NOTE_MAX, SignUpRequest, UserProfile, get_or_create_profile
from .selectors_sign_ups import blocked_email_domain, live_sign_ups, sign_up_standing
from .two_factor import (
    has_two_factor,
    obstacle,
    verify_second_factor,
    why_refused,
    within_tries,
)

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


# Names nobody signs up with: each would let an account pass for the server, its
# staff or a mailbox people write to about it. Compared without case.
RESERVED_USERNAMES = frozenset(
    {
        "abuse",
        "admin",
        "administrator",
        "contact",
        "help",
        "hostmaster",
        "info",
        "legal",
        "mod",
        "moderation",
        "moderator",
        "moderators",
        "mods",
        "moviebuff",
        "noreply",
        "no-reply",
        "official",
        "owner",
        "postmaster",
        "privacy",
        "root",
        "security",
        "staff",
        "support",
        "system",
        "team",
        "webmaster",
    }
)


# What a new name may be made of: Mastodon's rule for its own accounts. Its
# mentions match no other character, so a name spelled otherwise could not be
# written to from there, and an "@" in it would split the address WebFinger is
# asked for. Accounts named before the rule keep their names.
NEW_USERNAME_MAX = 30
NEW_USERNAME_CHARACTERS = RegexValidator(
    r"\A[A-Za-z0-9_]+\Z",
    message=_("Only letters without accents, digits and _."),
    code="invalid",
)


def _password_length_help() -> str:
    """The one password rule worth reading before typing; the others speak as errors."""
    for validator in password_validation.get_default_password_validators():
        if isinstance(validator, password_validation.MinimumLengthValidator):
            count = validator.min_length
            return ngettext(
                "At least %(count)d character", "At least %(count)d characters", count
            ) % {"count": count}
    return ""


class RegisterForm(UserCreationForm):
    username = UsernameField(
        label=_("Username"),
        help_text=_("Letters, digits and _"),
        max_length=NEW_USERNAME_MAX,
        validators=[NEW_USERNAME_CHARACTERS],
    )
    # Labelled here because the placeholder below is read off the label, and a
    # field declared without one has none yet: it said "None".
    email = forms.EmailField(label=_("Email"), required=True)
    note = forms.CharField(
        label=_("Why do you want to join?"),
        max_length=SIGN_UP_NOTE_MAX,
        widget=forms.Textarea(attrs={"rows": 3}),
    )
    # Labelled by the page itself, which links the rules and the terms.
    agree = forms.BooleanField(
        error_messages={"required": _("An account here comes with agreeing to them.")},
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
        if spelled in RESERVED_USERNAMES:
            raise forms.ValidationError(
                _("That name is kept for the server and its staff. Pick another one."),
                code="reserved",
            )
        # A name somebody has asked for and is waiting on is not free either.
        taken = spelled == FediInstanceActor.username() or (
            username and live_sign_ups().filter(username__iexact=username).exists()
        )
        if username and taken:
            raise forms.ValidationError(
                User._meta.get_field("username").error_messages["unique"], code="unique"
            )
        return username

    def clean_email(self):
        email = self.cleaned_data["email"]
        if blocked_email_domain(email):
            raise forms.ValidationError(
                _("Accounts with an address from this provider are not taken here."),
                code="blocked_domain",
            )
        return email

    def __init__(self, *args, asks_why: bool = False, confirms: bool = False, **kwargs):
        """``asks_why`` where the moderators want each applicant to say why they join;
        ``confirms`` where the server mails a link to confirm the address."""
        super().__init__(*args, **kwargs)
        if not asks_why:
            del self.fields["note"]
        if confirms:
            self.fields["email"].help_text = _("We will send a confirmation link there.")
        self.fields["password1"].help_text = _password_length_help()
        self.fields["password2"].help_text = ""
        # Apply Bootstrap classes to widgets
        for name, field in self.fields.items():
            if name == "agree":
                field.widget.attrs["class"] = "form-check-input"
                continue
            css = field.widget.attrs.get("class", "")
            field.widget.attrs["class"] = (css + " form-control").strip()
            # Provide sensible placeholders
            if not field.widget.attrs.get("placeholder"):
                field.widget.attrs["placeholder"] = field.label

    def save(self, commit=True):
        """Make the account, and keep when its owner agreed to the rules and terms."""
        user = super().save(commit=commit)
        if commit:
            profile = get_or_create_profile(user)
            profile.terms_accepted_at = timezone.now()
            profile.save(update_fields=["terms_accepted_at"])
        return user


class LoginForm(AuthenticationForm):
    # The sign-up these name and password are, when they are not an account yet.
    sign_up = None

    def clean(self):
        try:
            return super().clean()
        except forms.ValidationError:
            # Only with the right password: a stranger typing the name learns
            # nothing they would not learn from a wrong one.
            asked = sign_up_standing(
                self.cleaned_data.get("username"), self.cleaned_data.get("password")
            )
            if asked is None:
                raise
            self.sign_up = asked
            raise forms.ValidationError(_sign_up_said(asked), code="sign_up") from None

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        # Apply Bootstrap classes to widgets
        for field in self.fields.values():
            css = field.widget.attrs.get("class", "")
            field.widget.attrs["class"] = (css + " form-control").strip()
            if not field.widget.attrs.get("placeholder"):
                field.widget.attrs["placeholder"] = field.label


def _sign_up_said(asked: SignUpRequest) -> str:
    """What the sign-in page tells the applicant of where their request stands."""
    if asked.awaits_address:
        return _("Confirm your e-mail address first, with the link we sent to it.")
    if not asked.is_refused:
        return _("Your account is waiting for a moderator to accept it.")
    on = date_format(timezone.localtime(asked.refused_at), "DATE_FORMAT")
    if asked.refusal_reason:
        return _("A moderator turned your request down on %(date)s: %(reason)s") % {
            "date": on,
            "reason": asked.refusal_reason,
        }
    return _("A moderator turned your request down on %(date)s.") % {"date": on}


def _code_field(label, *, inputmode: str = "text") -> forms.CharField:
    return forms.CharField(
        label=label,
        max_length=32,
        widget=forms.TextInput(
            attrs={
                "class": "form-control",
                "autocomplete": "one-time-code",
                "inputmode": inputmode,
                "autocapitalize": "off",
                "spellcheck": "false",
            }
        ),
    )


def _password_field() -> forms.CharField:
    return forms.CharField(
        label=_("Your password"),
        strip=False,
        widget=forms.PasswordInput(
            attrs={"class": "form-control", "autocomplete": "current-password"}
        ),
    )


class SecondStepForm(forms.Form):
    """The code asked for after the password, from the app or a backup code."""

    code = _code_field(_("Code"))


class PasswordCheckForm(forms.Form):
    """The password again, before a change that a borrowed session should not make."""

    password = _password_field()

    def __init__(self, *args, user, **kwargs):
        super().__init__(*args, **kwargs)
        self.user = user

    def clean_password(self):
        password = self.cleaned_data["password"]
        if not self.user.check_password(password):
            raise forms.ValidationError(_("That is not your password."))
        return password


class ConfirmAppForm(PasswordCheckForm):
    """The password, and the first code from the app, which proves it holds the secret.

    The password because a session somebody else holds could otherwise turn the
    second step on with an app of theirs, and lock the owner out of their account.
    """

    code = _code_field(_("Code from the app"), inputmode="numeric")


class PasswordAndCodeForm(PasswordCheckForm):
    """The password and a code, before the second step is changed or turned off.

    The code because the password alone is what the second step is there to be
    more than: a session opened with it must not be able to undo it.
    """

    code = _code_field(_("Code from the app, or a backup code"))


class PasswordChangeWithCodeForm(PasswordChangeForm):
    """Django's password change, asking for a code too when the second step is on.

    Changing the password signs out every other session, so with the old
    password alone a borrowed session could shut the owner out of their own
    account, second step or not.
    """

    def __init__(self, user, *args, **kwargs):
        super().__init__(user, *args, **kwargs)
        if has_two_factor(user):
            self.fields["code"] = _code_field(_("Code from the app, or a backup code"))

    def clean(self):
        cleaned = super().clean()
        if "code" not in self.fields or self.errors:
            return cleaned
        if not within_tries(self.user):
            raise forms.ValidationError(_("Too many tries. Wait a few minutes and try again."))
        code = cleaned.get("code", "")
        in_the_way = obstacle(self.user, code)
        if verify_second_factor(self.user, code) is None:
            self.add_error("code", why_refused(in_the_way))
        return cleaned
