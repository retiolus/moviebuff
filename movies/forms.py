from django import forms
from django.utils.translation import gettext_lazy as _

from moviebuff.reviews import spoiler_form_field, spoils
from moviebuff.viewing_dates import ViewingDateForm
from moviebuff.visibility import default_for, kept_or_default, visibility_form_field

from .models import Watched

# Half a star at a time, lowest first, so that the star widget reads left to
# right and the arrow keys move through it the way it looks.
RATING_CHOICES = [(f"{half / 2:.1f}", f"{half / 2:.1f}") for half in range(1, 11)]


class WatchedForm(ViewingDateForm, forms.ModelForm):
    rating = forms.TypedChoiceField(
        label=_("Rating"),
        choices=RATING_CHOICES,
        coerce=float,
        required=False,
        empty_value=None,
    )
    review = forms.CharField(
        label=_("Review"),
        max_length=500,
        required=False,
        help_text=_("Optional, 500 characters at most."),
        widget=forms.Textarea(attrs={"class": "form-control", "rows": 4, "maxlength": 500}),
    )
    spoiler = spoiler_form_field()
    visibility = visibility_form_field()

    class Meta:
        model = Watched
        fields = ["rating", "review", "spoiler", "visibility"]

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        if not self.instance.pk:
            self.initial["visibility"] = default_for(getattr(self.instance, "user", None))
        if self.instance.pk and self.instance.rating is not None:
            # A rating stored off the half-star scale would check no radio at
            # all, and the next save would silently clear it.
            half_star = min(max(round(self.instance.rating * 2) / 2, 0.5), 5.0)
            self.initial["rating"] = f"{half_star:.1f}"

    def clean_visibility(self):
        return kept_or_default(self.cleaned_data.get("visibility"), self.instance)

    def clean(self):
        cleaned = super().clean()
        cleaned["spoiler"] = spoils(cleaned)
        return cleaned
