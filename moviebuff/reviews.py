"""Review row and log forms shared by films and series: spoiler flag, star scale, viewing form."""

from typing import Any

from django import forms
from django.contrib.auth.base_user import AbstractBaseUser
from django.core.validators import MaxLengthValidator
from django.db.models import F
from django.utils import translation
from django.utils.formats import number_format
from django.utils.functional import lazy
from django.utils.text import normalize_newlines
from django.utils.translation import gettext
from django.utils.translation import gettext_lazy as _

from fedi.audience import shown_as
from fedi.models import FediReply
from fedi.selectors import NO_STRIP, note_address
from fedi.services.markup import mentioned_names
from moviebuff.languages import base_language, language_form_field
from moviebuff.shelf_rows import asks_before_retracting
from moviebuff.viewing_dates import ViewingDateForm
from moviebuff.viewings import REVIEW_LENGTH, comes_after, grade_of
from moviebuff.visibility import default_for, kept_or_default, visibility_form_field
from movies.models import Watched
from tv.models import TvWatch

# Half a star at a time, lowest first, so the arrow keys move through the star widget as it looks.
RATING_CHOICES = [(f"{half / 2:.1f}", f"{half / 2:.1f}") for half in range(1, 11)]


def spoiler_form_field() -> forms.BooleanField:
    return forms.BooleanField(
        label=_("This review contains spoilers"),
        required=False,
        help_text=_("Readers see a warning first, and open it if they want to."),
        widget=forms.CheckboxInput(attrs={"class": "form-check-input"}),
    )


def as_the_browser_counts(text: str) -> int:
    """A line break is one character and an emoji two, as ``maxlength`` counts them."""
    return len(normalize_newlines(text).encode("utf-16-le")) // 2


class _AtMostAsTheBrowserCounts(MaxLengthValidator):
    def clean(self, x):
        return as_the_browser_counts(x)


class ReviewField(forms.CharField):
    """A review, as long as the browser lets one be typed: posted, a line break is two."""

    def __init__(self, *, max_length: int, **kwargs):
        super().__init__(max_length=max_length, **kwargs)
        self.validators = [
            *(v for v in self.validators if not isinstance(v, MaxLengthValidator)),
            _AtMostAsTheBrowserCounts(max_length),
        ]

    def to_python(self, value):
        return normalize_newlines(super().to_python(value))


def review_limit(saved: str | None) -> int:
    """How long a review may be: a longer one brought from elsewhere may shrink, never grow."""
    return max(REVIEW_LENGTH, as_the_browser_counts(saved or ""))


def _at_most(limit: int) -> str:
    return gettext("Optional, %(limit)s characters at most.") % {
        "limit": number_format(limit, force_grouping=True)
    }


def review_form_field(limit: int) -> ReviewField:
    return ReviewField(
        label=_("Review"),
        max_length=limit,
        required=False,
        help_text=lazy(_at_most, str)(limit),
        widget=forms.Textarea(attrs={"class": "form-control", "rows": 4, "maxlength": limit}),
    )


def spoils(cleaned: dict) -> bool:
    """Whether a log form's cleaned data marks its review as a spoiler (no words, no fold)."""
    return bool(cleaned.get("spoiler") and cleaned.get("review"))


def written_in(cleaned: dict) -> str:
    """The language a log form's cleaned data says its review is in; none without one."""
    return cleaned.get("language", "") if cleaned.get("review") else ""


def writing_language(user: AbstractBaseUser | None) -> str:
    """The language of a member's last review or reply, else the page's; none for a visitor.

    Read once per user object.
    """
    if user is None or not user.is_authenticated:
        return ""
    if (kept := getattr(user, "_writing_language", None)) is not None:
        return kept
    user._writing_language = _last_language(user)
    return user._writing_language


def language_to_offer(user: AbstractBaseUser | None, entry: Any) -> str:
    """The language a form starts on: ``entry``'s once it has a review, else the one offered."""
    return entry.language if entry is not None and entry.review else writing_language(user)


def _last_language(user: AbstractBaseUser) -> str:
    actor_id = getattr(getattr(user, "fediactor", None), "actor_id", "")
    said = [
        Watched.objects.filter(user=user).annotate(at=F("created_at")),
        TvWatch.objects.filter(user=user).annotate(at=F("created_at")),
    ]
    if actor_id:
        said.append(FediReply.objects.filter(author_actor_id=actor_id).annotate(at=F("published")))
    # A viewing logged before rows were dated has no moment to be the last at.
    latest = [
        row
        for rows in said
        if (
            row := rows.exclude(language="")
            .filter(at__isnull=False)
            .order_by("-at")
            .values("language", "at")
            .first()
        )
    ]
    if latest:
        return max(latest, key=lambda row: row["at"])["language"]
    return base_language(translation.get_language())


class GradeForm(ViewingDateForm):
    rating = forms.TypedChoiceField(
        label=_("Rating"),
        choices=RATING_CHOICES,
        coerce=float,
        required=False,
        empty_value=None,
    )
    review = review_form_field(REVIEW_LENGTH)
    language = language_form_field()
    spoiler = spoiler_form_field()
    visibility = visibility_form_field()

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.fields["review"] = review_form_field(review_limit(self.initial.get("review")))

    def clean_review(self):
        written = self.cleaned_data["review"]
        saved = self.initial.get("review") or ""
        # Saved unchanged, a review keeps the text it was stored with: a rewrite would post it.
        return saved if normalize_newlines(saved).strip() == written else written

    def clean(self) -> dict[str, Any]:
        cleaned = super().clean()
        cleaned["language"] = written_in(cleaned)
        return cleaned


# What a viewing's grade is made of, in :func:`moviebuff.viewings.grade_of`'s order.
GRADE_FIELDS = ("rating", "review", "spoiler", "language")


class LogForm(GradeForm, forms.ModelForm):
    """One viewing's form; a rewatch of ``graded``, the viewing holding the grade, has no grade."""

    def __init__(self, *args, graded=None, **kwargs):
        if graded is not None:
            # Before the form is built: the review's limit is read from it.
            kwargs["initial"] = {
                **(kwargs.get("initial") or {}),
                "review": graded.review,
                "spoiler": graded.spoiler,
                "language": graded.language,
            }
        super().__init__(*args, **kwargs)
        if not self.instance.pk:
            self.initial["visibility"] = default_for(getattr(self.instance, "user", None))
        self.initial["language"] = language_to_offer(
            getattr(self.instance, "user", None), graded or self.instance
        )
        rating = (graded or self.instance).rating
        if rating is not None:
            # A rating off the half-star scale would check no radio, and the next save would clear
            # it.
            half_star = min(max(round(rating * 2) / 2, 0.5), 5.0)
            self.initial["rating"] = f"{half_star:.1f}"
        self.rewatch_of = (
            graded if graded is not None and comes_after(self.instance, graded) else None
        )
        if self.rewatch_of is not None:
            # Validated though disabled: an imported review's language may be one not offered.
            self.initial["language"] = ""
            for name in GRADE_FIELDS:
                self.fields[name].disabled = True

    def clean_visibility(self):
        return kept_or_default(self.cleaned_data.get("visibility"), self.instance)

    def clean(self):
        cleaned = super().clean()
        cleaned["spoiler"] = spoils(cleaned)
        if self.rewatch_of is not None:
            # Exactly as held: the radios' rounding to a half star would rewrite it.
            cleaned.update(zip(GRADE_FIELDS, grade_of(self.rewatch_of), strict=True))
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
        # Who its words link: the accounts its note names.
        "mentioned": mentioned_names(getattr(entry.activity, "payload", {}).get("object")),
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
