from django import forms
from django.utils.translation import gettext_lazy as _
from django.utils.translation import ngettext

from fedi.audience import Visibility
from fedi.services.recap_pieces import PICTURES_MOST
from imports.forms import UploadForm
from users.models import GUEST_KEPT_FOR

from .models import POST, Moment, Recap

# What a post says before the link, at most: room for a sentence or two.
POST_MAX_LENGTH = 500


class RecapForm(forms.ModelForm):
    class Meta:
        model = Recap
        fields = ["audience"]
        widgets = {"audience": forms.RadioSelect}


class PublishForm(forms.Form):
    text = forms.CharField(
        label=_("Words before the link"),
        max_length=POST_MAX_LENGTH,
        widget=forms.Textarea(attrs={"rows": 3, "class": "form-control"}),
    )
    visibility = forms.ChoiceField(
        label=_("Who sees the post"),
        widget=forms.Select(attrs={"class": "form-select w-auto"}),
    )

    # Which of them the recap holds is the service's to say: it may be drawn again meanwhile.
    pictures = forms.MultipleChoiceField(
        required=False, choices=[*Moment.choices, (POST, _("Link picture"))]
    )

    def __init__(self, *args, visibilities=(), **kwargs):
        super().__init__(*args, **kwargs)
        self.fields["visibility"].choices = [
            choice for choice in Visibility.choices if choice[0] in visibilities
        ]

    def clean_pictures(self):
        ticked = list(dict.fromkeys(self.cleaned_data["pictures"]))
        if len(ticked) > PICTURES_MOST:
            raise forms.ValidationError(
                _("Tick %(most)s pictures at most."), params={"most": PICTURES_MOST}
            )
        return ticked


class PicturesForm(forms.Form):
    moment = forms.MultipleChoiceField(
        choices=[*Moment.choices, (POST, _("Post"))],
        error_messages={"required": _("Tick at least one picture.")},
    )


class GuestUploadForm(UploadForm):
    """A visitor's export, with their word that it may be kept for the week a guest's is."""

    keep = forms.BooleanField(error_messages={"required": _("Tick this box to see your recap.")})

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        days = GUEST_KEPT_FOR.days
        self.fields["keep"].label = ngettext(
            "Keep my history here for %(days)d day, for my recap and my account if I join.",
            "Keep my history here for %(days)d days, for my recap and my account if I join.",
            days,
        ) % {"days": days}
