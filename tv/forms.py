"""Forms for logging a TV viewing and setting a shelf state."""

import datetime

from django import forms
from django.utils import timezone
from django.utils.translation import gettext_lazy as _

from moviebuff.visibility import default_for, kept_or_default, visibility_form_field

from .models import TvProgress, TvWatch

# Half a star at a time, lowest first, so the widget reads left to right and the
# arrow keys move through it the way it looks. The same scale the movie log uses.
RATING_CHOICES = [(f"{half / 2:.1f}", f"{half / 2:.1f}") for half in range(1, 11)]


class TvWatchForm(forms.ModelForm):
    """The one log per subject, edited in place — the movie log at any TV level.

    The subject (show, season or episode) is set on the instance by the view;
    the form only carries what a member fills in.
    """

    watched_date = forms.DateField(
        label=_("Watched on"),
        widget=forms.DateInput(attrs={"type": "date", "class": "form-control"}, format="%Y-%m-%d"),
        input_formats=["%Y-%m-%d"],
    )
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
    spoiler = forms.BooleanField(
        label=_("This review contains spoilers"),
        required=False,
        help_text=_(
            "Readers here and on other servers see a warning first, and open it if they want to."
        ),
        widget=forms.CheckboxInput(attrs={"class": "form-check-input"}),
    )
    visibility = visibility_form_field()

    class Meta:
        model = TvWatch
        fields = ["watched_date", "rating", "review", "spoiler", "visibility"]

    def clean_visibility(self):
        return kept_or_default(self.cleaned_data.get("visibility"), self.instance)

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        # A ModelForm seeds self.initial from the instance and prefers it over a
        # field's own initial, so the date box is filled here, in local time.
        watched_at = timezone.localtime(self.instance.watched_date) if self.instance.pk else None
        self.initial["watched_date"] = watched_at.date() if watched_at else timezone.localdate()
        if not self.instance.pk:
            self.initial["visibility"] = default_for(getattr(self.instance, "user", None))
        if self.instance.pk and self.instance.rating is not None:
            # A grade off the half-star scale would check no radio at all, and
            # the next save would silently clear it.
            half_star = min(max(round(self.instance.rating * 2) / 2, 0.5), 5.0)
            self.initial["rating"] = f"{half_star:.1f}"

    def clean(self):
        # The model keeps an aware datetime but nothing shows the time, so the
        # form asks only for a day. Editing keeps the time it was stored with
        # rather than dragging it to midnight.
        cleaned = super().clean()
        watched_on = cleaned.get("watched_date")
        if watched_on:
            at = (
                timezone.localtime(self.instance.watched_date).time()
                if self.instance.pk
                else datetime.time()
            )
            cleaned["watched_date"] = timezone.make_aware(datetime.datetime.combine(watched_on, at))
        # A warning over no words would fold nothing, and say so to every server.
        cleaned["spoiler"] = bool(cleaned.get("spoiler") and cleaned.get("review"))
        return cleaned


class TvMarkWatchedForm(forms.Form):
    """Date, grade and review for a watched mark spread across a subject's episodes.

    The movie log form carried up to a show or a season: the same three fields the
    member fills in, but the viewing they describe is written by the service across
    the episodes the picker checked, so this only validates — which is why it is a
    plain form, not the ModelForm :class:`TvWatchForm` is. The checkboxes naming the
    seasons or episodes are read straight off the POST, since they are as many as
    the subject has.
    """

    watched_date = forms.DateField(
        label=_("Watched on"),
        widget=forms.DateInput(attrs={"type": "date", "class": "form-control"}, format="%Y-%m-%d"),
        input_formats=["%Y-%m-%d"],
    )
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
    spoiler = forms.BooleanField(
        label=_("This review contains spoilers"),
        required=False,
        help_text=_(
            "Readers here and on other servers see a warning first, and open it if they want to."
        ),
        widget=forms.CheckboxInput(attrs={"class": "form-check-input"}),
    )
    visibility = visibility_form_field()

    def clean(self):
        # The subject stores an aware datetime but nothing shows the time; a mark
        # made today is dated to the start of the day, in local time.
        cleaned = super().clean()
        day = cleaned.get("watched_date")
        if day:
            cleaned["watched_date"] = timezone.make_aware(
                datetime.datetime.combine(day, datetime.time())
            )
        return cleaned


class TvProgressForm(forms.Form):
    """Validate the one thing a standing control submits: which state.

    The intention axis has no form of its own — putting a series on the watchlist
    or taking it off carries no field at all, so its two views read nothing but
    the subject in the URL.
    """

    state = forms.ChoiceField(choices=TvProgress.STATE_CHOICES)
