"""What a review says about itself, for a film and a series alike."""

from django import forms
from django.utils.translation import gettext_lazy as _


def spoiler_form_field() -> forms.BooleanField:
    """The box an author ticks to say their review gives the title away."""
    return forms.BooleanField(
        label=_("This review contains spoilers"),
        required=False,
        help_text=_(
            "Readers here and on other servers see a warning first, and open it if they want to."
        ),
        widget=forms.CheckboxInput(attrs={"class": "form-check-input"}),
    )


def spoils(cleaned: dict) -> bool:
    """Whether a log form's cleaned data marks its review as a spoiler.

    A warning over no words would fold nothing, and say so to every server.
    """
    return bool(cleaned.get("spoiler") and cleaned.get("review"))
