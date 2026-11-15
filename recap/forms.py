from django import forms
from django.utils.translation import gettext_lazy as _

from fedi.audience import Visibility

from .models import Recap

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
    # Not "only me": a post addressed to nobody is not a way to share anything.
    visibility = forms.ChoiceField(
        label=_("Who sees the post"),
        choices=[choice for choice in Visibility.choices if choice[0] != Visibility.DIRECT],
        widget=forms.Select(attrs={"class": "form-select w-auto"}),
    )
