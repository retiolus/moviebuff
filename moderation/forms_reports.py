"""The forms of reports: a member's, the public notice, and the moderators' own."""

from django import forms
from django.core.validators import URLValidator
from django.utils.translation import gettext_lazy as _

from fedi.models import NOTE_ID_MAX, REPORT_POSTS_MAX, ReportCategory, ReportOutcome

from .models import REPORT_NOTE_MAX
from .selectors import active_rules

# What a member writes on their report: a paragraph, as Mastodon asks.
MEMBER_COMMENT_MAX = 1000
# A notice is held to substantiate what it says (DSA art. 16(2)(a)): longer.
NOTICE_EXPLANATION_MAX = 3000
# How many addresses one notice may name.
NOTICE_LOCATIONS_MAX = 10

CATEGORY_HINTS = {
    ReportCategory.SPAM: _("Advertising, scams, or the same thing posted over and over."),
    ReportCategory.ILLEGAL: _("Something you believe the law forbids."),
    ReportCategory.VIOLATION: _("Tick the rules it breaks below."),
    ReportCategory.OTHER: _("Something the moderators should look at that is none of these."),
}


class _RuleChoice(forms.ModelMultipleChoiceField):
    def label_from_instance(self, obj):
        return obj.text


class _Categorised(forms.Form):
    """A category, and the rules that go with "breaks a rule"."""

    # Whether the report already cites a rule retired since, which counts as
    # one even when no box is ticked.
    cites_retired = False

    category = forms.ChoiceField(
        label=_("What is wrong with it?"),
        choices=ReportCategory.choices,
        widget=forms.RadioSelect(attrs={"class": "form-check-input"}),
    )
    rules = _RuleChoice(
        label=_("Which rules does it break?"),
        queryset=active_rules().none(),
        required=False,
        widget=forms.CheckboxSelectMultiple(attrs={"class": "form-check-input"}),
    )

    def __init__(self, *args, keep_violation=False, **kwargs):
        super().__init__(*args, **kwargs)
        self.fields["rules"].queryset = active_rules()
        if not keep_violation and not self.fields["rules"].queryset.exists():
            # Without a published rule there is none to say was broken.
            self.fields["category"].choices = [
                choice
                for choice in self.fields["category"].choices
                if choice[0] != ReportCategory.VIOLATION
            ]

    def clean(self):
        cleaned = super().clean()
        if cleaned.get("category") == ReportCategory.VIOLATION:
            if not cleaned.get("rules") and not self.cites_retired:
                self.add_error("rules", _("Tick at least one rule."))
        else:
            cleaned["rules"] = []
        return cleaned


class MemberReportForm(_Categorised):
    """A member's report of an account, with as many of its recent posts as they tick.

    The view says which posts may be ticked and checks the account before
    anything is kept.
    """

    account = forms.CharField(max_length=NOTE_ID_MAX, required=False, widget=forms.HiddenInput)
    post = forms.CharField(max_length=NOTE_ID_MAX, required=False, widget=forms.HiddenInput)
    posts = forms.MultipleChoiceField(
        label=_("Posts to include"),
        required=False,
        widget=forms.CheckboxSelectMultiple(attrs={"class": "form-check-input"}),
    )
    comment = forms.CharField(
        label=_("Anything the moderators should know?"),
        help_text=_("Optional. Only this server's moderators read it."),
        max_length=MEMBER_COMMENT_MAX,
        required=False,
        strip=True,
        widget=forms.Textarea(attrs={"class": "form-control", "rows": 4}),
    )
    forward = forms.BooleanField(required=False)

    def __init__(self, *args, offered=(), **kwargs):
        super().__init__(*args, **kwargs)
        self.fields["posts"].choices = [(post["note_id"], post["note_id"]) for post in offered]

    def clean_posts(self):
        posts = self.cleaned_data["posts"]
        if len(posts) > REPORT_POSTS_MAX:
            raise forms.ValidationError(
                _("Tick %(count)d posts at most.") % {"count": REPORT_POSTS_MAX}
            )
        return posts

    def clean(self):
        cleaned = super().clean()
        if not cleaned.get("account") and not cleaned.get("post"):
            raise forms.ValidationError(_("Nothing was named to report."))
        return cleaned


class NoticeForm(_Categorised):
    """A notice from anybody, member or not: what the Digital Services Act asks of one."""

    locations = forms.CharField(
        label=_("Where is it?"),
        widget=forms.Textarea(
            attrs={"class": "form-control", "rows": 3, "inputmode": "url", "spellcheck": "false"}
        ),
    )
    explanation = forms.CharField(
        label=_("Why are you reporting it?"),
        help_text=_(
            "Explain what is wrong with it, and for illegal content which law you believe "
            "it breaks and why."
        ),
        max_length=NOTICE_EXPLANATION_MAX,
        strip=True,
        widget=forms.Textarea(attrs={"class": "form-control", "rows": 6}),
    )
    child_abuse = forms.BooleanField(
        label=_("It shows the sexual abuse of a child"),
        help_text=_("Then you may leave your name and e-mail address out."),
        required=False,
        widget=forms.CheckboxInput(attrs={"class": "form-check-input"}),
    )
    name = forms.CharField(
        label=_("Your name"),
        max_length=200,
        required=False,
        strip=True,
        widget=forms.TextInput(attrs={"class": "form-control", "autocomplete": "name"}),
    )
    email = forms.EmailField(
        label=_("Your e-mail address"),
        max_length=254,
        help_text=_("Where the moderators tell you they received it, and what they decided."),
        required=False,
        widget=forms.EmailInput(attrs={"class": "form-control", "autocomplete": "email"}),
    )
    good_faith = forms.BooleanField(
        label=_("I believe in good faith that what this notice says is accurate and complete."),
        widget=forms.CheckboxInput(attrs={"class": "form-check-input"}),
    )
    # Left empty by people, whose browsers never show it; filled by the robots
    # that fill in every field they find.
    website = forms.CharField(
        required=False,
        widget=forms.TextInput(attrs={"tabindex": "-1", "autocomplete": "off"}),
    )

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.fields["category"].initial = ReportCategory.ILLEGAL
        self.fields["locations"].help_text = _(
            "The address of each post or account, one per line, as your browser shows it. "
            "Up to %(count)d, all by the same account."
        ) % {"count": NOTICE_LOCATIONS_MAX}

    def clean_locations(self):
        lines = [line.strip() for line in self.cleaned_data["locations"].splitlines()]
        lines = list(dict.fromkeys(line for line in lines if line))
        if not lines:
            raise forms.ValidationError(_("Give the address of what you are reporting."))
        if len(lines) > NOTICE_LOCATIONS_MAX:
            raise forms.ValidationError(
                _("Name %(count)d addresses at most.") % {"count": NOTICE_LOCATIONS_MAX}
            )
        check = URLValidator(schemes=["https", "http"])
        for line in lines:
            try:
                if len(line) > NOTE_ID_MAX:
                    raise forms.ValidationError("too long")
                check(line)
            except forms.ValidationError as err:
                raise forms.ValidationError(
                    _("“%(address)s” is not a web address.") % {"address": line[:100]}
                ) from err
        return lines

    def clean(self):
        cleaned = super().clean()
        if not cleaned.get("child_abuse"):
            if not cleaned.get("name"):
                self.add_error("name", _("Give your name, or tick the box above if it applies."))
            if not cleaned.get("email") and "email" not in self.errors:
                self.add_error(
                    "email", _("Give your e-mail address, or tick the box above if it applies.")
                )
        return cleaned


class CloseForm(forms.Form):
    outcome = forms.ChoiceField(
        label=_("How did it end?"),
        choices=ReportOutcome.choices,
        widget=forms.RadioSelect(attrs={"class": "form-check-input"}),
    )
    note = forms.CharField(
        label=_("Note for the other moderators"),
        help_text=_("Optional. Never shown to whoever reported it."),
        max_length=REPORT_NOTE_MAX,
        required=False,
        strip=True,
        widget=forms.Textarea(attrs={"class": "form-control", "rows": 2}),
    )
    with_the_others = forms.BooleanField(required=False)


class BulkCloseForm(forms.Form):
    reports = forms.TypedMultipleChoiceField(coerce=int)
    outcome = forms.ChoiceField(choices=ReportOutcome.choices)

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        # Whatever the page showed: the service closes only those still open.
        raw = self.data.getlist("reports") if hasattr(self.data, "getlist") else []
        self.fields["reports"].choices = [(value, value) for value in raw if value.isdigit()]


class RecategoriseForm(_Categorised):
    category = forms.ChoiceField(
        label=_("Category"),
        choices=ReportCategory.choices,
        widget=forms.Select(attrs={"class": "form-select"}),
    )


class NoteForm(forms.Form):
    text = forms.CharField(
        label=_("Note for the other moderators"),
        max_length=REPORT_NOTE_MAX,
        strip=True,
        widget=forms.Textarea(attrs={"class": "form-control", "rows": 3}),
    )
