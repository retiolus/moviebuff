from django import forms
from django.utils.translation import gettext_lazy as _

from fedi.audience import Visibility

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

    def __init__(self, *args, visibilities=(), **kwargs):
        super().__init__(*args, **kwargs)
        self.fields["visibility"].choices = [
            choice for choice in Visibility.choices if choice[0] in visibilities
        ]


class PicturesForm(forms.Form):
    moment = forms.MultipleChoiceField(
        choices=[*Moment.choices, (POST, _("Post"))],
        error_messages={"required": _("Tick at least one picture.")},
    )
