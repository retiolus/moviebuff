"""Forms for logging a TV viewing and setting a shelf state."""

from django import forms
from django.utils.translation import gettext_lazy as _

from moviebuff.reviews import spoiler_form_field, spoils
from moviebuff.viewing_dates import Precision, ViewingDateForm
from moviebuff.visibility import default_for, kept_or_default, visibility_form_field

from .models import TvProgress, TvWatch

# Half a star at a time, lowest first, so the widget reads left to right and the
# arrow keys move through it the way it looks. The same scale the movie log uses.
RATING_CHOICES = [(f"{half / 2:.1f}", f"{half / 2:.1f}") for half in range(1, 11)]


class TvWatchForm(ViewingDateForm, forms.ModelForm):
    """The one log per subject, edited in place — the movie log at any TV level.

    The subject (show, season or episode) is set on the instance by the view;
    the form only carries what a member fills in.
    """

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
        model = TvWatch
        fields = ["rating", "review", "spoiler", "visibility"]

    def clean_visibility(self):
        return kept_or_default(self.cleaned_data.get("visibility"), self.instance)

    def __init__(self, *args, graded=None, **kwargs):
        """``graded`` is the viewing holding the subject's grade, when it is not this one."""
        super().__init__(*args, **kwargs)
        if not self.instance.pk:
            self.initial["visibility"] = default_for(getattr(self.instance, "user", None))
        if graded is not None:
            self.initial.update(review=graded.review, spoiler=graded.spoiler)
        rating = (graded or self.instance).rating
        if rating is not None:
            # A grade off the half-star scale would check no radio at all, and
            # the next save would silently clear it.
            half_star = min(max(round(rating * 2) / 2, 0.5), 5.0)
            self.initial["rating"] = f"{half_star:.1f}"

    def clean(self):
        cleaned = super().clean()
        cleaned["spoiler"] = spoils(cleaned)
        return cleaned


class TvMarkWatchedForm(ViewingDateForm):
    """Date, grade and review for a viewing spread across a subject's episodes.

    The movie log form carried up to a show or a season: the same three fields the
    member fills in, but the viewing they describe is written by the service across
    the episodes the picker checked, so this only validates — which is why it is a
    plain form, not the ModelForm :class:`TvWatchForm` is. The checkboxes naming the
    seasons or episodes are read straight off the POST, since they are as many as
    the subject has.
    """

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


class TvCatchUpForm(ViewingDateForm):
    """The day and audience of an evening spent on what aired since a viewing.

    A day and nothing vaguer: the episodes join a run, and a run is one evening.
    The boxes naming the episodes are read straight off the POST, as the picker's are.
    """

    visibility = visibility_form_field()

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.fields["watched_date"].help_text = ""

    def clean(self):
        cleaned = super().clean()
        if "watched_date" not in self.errors and cleaned["watched_precision"] != Precision.DAY:
            self.add_error("watched_date", _("Give the day you watched them."))
        return cleaned


class TvProgressForm(forms.Form):
    """Validate the one thing a standing control submits: which state.

    The intention axis has no form of its own — putting a series on the watchlist
    or taking it off carries no field at all, so its two views read nothing but
    the subject in the URL.
    """

    state = forms.ChoiceField(
        choices=[(s, label) for s, label in TvProgress.STATE_CHOICES if s != TvProgress.WATCHED]
    )
