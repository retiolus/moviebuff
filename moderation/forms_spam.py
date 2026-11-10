"""The forms of the held mentions, the mention filter and the hashtags."""

from django import forms
from django.utils.translation import gettext_lazy as _

from fedi.hashtags import hashtag_key

KEYWORDS_MAX_LINES = 200
KEYWORDS_MAX_CHARS = 5000
KEYWORD_MAX = 100
HASHTAG_MAX = 100
# A decision covers at most a page of the queue, and a few more for a sender's other notes.
NOTES_MOST = 200
ACTIONS = ("release", "reject", "suspend")


class HeldDecisionForm(forms.Form):
    """What to do about the notes ticked, which the page named by their ids."""

    notes = forms.MultipleChoiceField(choices=(), required=False)
    action = forms.ChoiceField(choices=[(action, action) for action in ACTIONS])

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        posted = self.data.getlist("notes") if hasattr(self.data, "getlist") else []
        self.fields["notes"].choices = [
            (value, value) for value in posted if value and "\x00" not in value
        ]

    def clean_notes(self):
        notes = self.cleaned_data["notes"]
        if not notes:
            raise forms.ValidationError(_("Tick at least one note."), code="none")
        if len(notes) > NOTES_MOST:
            raise forms.ValidationError(
                _("Decide at most %(count)d notes at once.") % {"count": NOTES_MOST},
                code="too_many",
            )
        return notes


class SpamSettingsForm(forms.Form):
    enabled = forms.BooleanField(
        label=_("Hold mentions that look like spam"),
        help_text=_(
            "Only a stranger's post that mentions members here is looked at: nothing is "
            "stored or shown to the members until a moderator releases it."
        ),
        required=False,
        widget=forms.CheckboxInput(attrs={"class": "form-check-input"}),
    )
    min_mentions = forms.IntegerField(
        label=_("Members mentioned at once"),
        help_text=_("A post that mentions at least this many members here is held."),
        min_value=1,
        max_value=50,
        widget=forms.NumberInput(attrs={"class": "form-control"}),
    )
    new_account_hours = forms.IntegerField(
        label=_("Hours an account counts as new"),
        help_text=_("A post with a link, from an account this server saw less long ago, is held."),
        min_value=1,
        max_value=720,
        widget=forms.NumberInput(attrs={"class": "form-control"}),
    )
    keywords = forms.CharField(
        label=_("Listed words"),
        help_text=_(
            "One word or phrase a line, matched without regard to case. A post that "
            "contains one is held."
        ),
        required=False,
        max_length=KEYWORDS_MAX_CHARS,
        widget=forms.Textarea(attrs={"class": "form-control", "rows": 5}),
    )
    kept_days = forms.IntegerField(
        label=_("Days a held post is kept"),
        help_text=_("Past them, what nobody released is dropped."),
        min_value=1,
        max_value=90,
        widget=forms.NumberInput(attrs={"class": "form-control"}),
    )

    def clean_keywords(self):
        lines = []
        for line in self.cleaned_data["keywords"].replace("\x00", "").splitlines():
            line = " ".join(line.split())
            if line and line.casefold() not in {kept.casefold() for kept in lines}:
                lines.append(line)
        if len(lines) > KEYWORDS_MAX_LINES:
            raise forms.ValidationError(
                _("List at most %(count)d words or phrases.") % {"count": KEYWORDS_MAX_LINES},
                code="too_many",
            )
        if any(len(line) > KEYWORD_MAX for line in lines):
            raise forms.ValidationError(
                _("A word or phrase is at most %(count)d characters.") % {"count": KEYWORD_MAX},
                code="too_long",
            )
        return "\n".join(lines)


class HashtagForm(forms.Form):
    name = forms.CharField(
        label=_("Hashtag"),
        help_text=_("With or without the #. Capitals and accents are ignored."),
        max_length=HASHTAG_MAX + 1,
        widget=forms.TextInput(attrs={"class": "form-control", "autocomplete": "off"}),
    )

    def clean_name(self):
        key = hashtag_key(self.cleaned_data["name"].replace("\x00", ""))
        if not key or any(ch.isspace() for ch in key) or "#" in key:
            raise forms.ValidationError(_("That is not a hashtag."), code="invalid")
        if len(key) > HASHTAG_MAX:
            raise forms.ValidationError(_("That hashtag is too long."), code="too_long")
        return key
