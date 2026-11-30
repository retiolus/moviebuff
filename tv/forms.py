"""Forms for logging a TV viewing and setting a shelf state."""

from django import forms
from django.utils.translation import gettext_lazy as _

from moviebuff.reviews import GradeForm, LogForm
from moviebuff.viewing_dates import Precision, ViewingDateForm
from moviebuff.visibility import visibility_form_field

from .models import TvProgress, TvWatch


class TvWatchForm(LogForm):
    """The one log per subject, edited in place: the movie log at any TV level."""

    class Meta:
        model = TvWatch
        fields = ["rating", "review", "language", "spoiler", "visibility"]


class TvMarkWatchedForm(GradeForm):
    """Date, grade and review for a viewing spread across a subject's episodes.

    A plain form: the service writes the viewings; the picker's checkboxes are read off the POST.
    """


class TvCatchUpForm(ViewingDateForm):
    """The day and audience of an evening spent on what aired since a viewing.

    A day and nothing vaguer: a run is one evening.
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
    """Validate the one thing a standing control submits: which state."""

    state = forms.ChoiceField(
        choices=[(s, label) for s, label in TvProgress.STATE_CHOICES if s != TvProgress.WATCHED]
    )
