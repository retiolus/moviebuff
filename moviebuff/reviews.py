"""Review row and log forms shared by films and series: spoiler flag, star scale, viewing form."""

from django import forms
from django.utils.translation import gettext
from django.utils.translation import gettext_lazy as _

from fedi.audience import shown_as
from fedi.selectors import NO_STRIP, note_address
from moviebuff.shelf_rows import asks_before_retracting
from moviebuff.viewing_dates import ViewingDateForm
from moviebuff.visibility import default_for, kept_or_default, visibility_form_field

# Half a star at a time, lowest first, so the arrow keys move through the star widget as it looks.
RATING_CHOICES = [(f"{half / 2:.1f}", f"{half / 2:.1f}") for half in range(1, 11)]


def spoiler_form_field() -> forms.BooleanField:
    return forms.BooleanField(
        label=_("This review contains spoilers"),
        required=False,
        help_text=_(
            "Readers here and on other servers see a warning first, and open it if they want to."
        ),
        widget=forms.CheckboxInput(attrs={"class": "form-check-input"}),
    )


def spoils(cleaned: dict) -> bool:
    """Whether a log form's cleaned data marks its review as a spoiler (no words, no fold)."""
    return bool(cleaned.get("spoiler") and cleaned.get("review"))


class GradeForm(ViewingDateForm):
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


class LogForm(GradeForm, forms.ModelForm):
    def __init__(self, *args, graded=None, **kwargs):
        super().__init__(*args, **kwargs)
        if not self.instance.pk:
            self.initial["visibility"] = default_for(getattr(self.instance, "user", None))
        if graded is not None:
            self.initial.update(review=graded.review, spoiler=graded.spoiler)
        rating = (graded or self.instance).rating
        if rating is not None:
            # A rating off the half-star scale would check no radio, and the next save would clear
            # it.
            half_star = min(max(round(rating * 2) / 2, 0.5), 5.0)
            self.initial["rating"] = f"{half_star:.1f}"

    def clean_visibility(self):
        return kept_or_default(self.cleaned_data.get("visibility"), self.instance)

    def clean(self):
        cleaned = super().clean()
        cleaned["spoiler"] = spoils(cleaned)
        return cleaned


def review_row(entry, strips, own=False) -> dict:
    """Shape a member's viewing of a film or a series as one row of its title's reviews.

    The reader's own row adds correcting and taking back.
    """
    profile = getattr(entry.user, "userprofile", None)
    row = {
        "id": entry.id,
        "user": entry.user,
        "avatar_url": getattr(profile, "avatar_url", "") or "",
        "watched_date": entry.watched_date,
        "watched_precision": entry.watched_precision,
        "rating": entry.rating,
        "review": entry.review,
        # The author's own word that it gives the title away, folding it for everybody else.
        "warning": gettext("Marked as a spoiler by its author")
        if entry.spoiler and not own
        else "",
        "says_spoiler": entry.spoiler and own,
        "own": own,
        **strips.get(note_address(entry), NO_STRIP),
    }
    if own:
        row["asks"] = asks_before_retracting(entry)
        # Who may read it is a fact about the post, not the viewing: only the reader's own row says
        # it.
        row["visibility"] = shown_as(
            getattr(entry.activity, "visibility", ""),
            entry.activity.payload.get("object") if entry.activity else None,
            ours=True,
        )
    return row
