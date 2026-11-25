"""The language a member's words are labelled with, for the forms written by hand."""

from django import template

from moviebuff.languages import language_choices
from moviebuff.reviews import writing_language

register = template.Library()


@register.simple_tag(takes_context=True)
def offered_language(context) -> str:
    """The language the reader's next words are offered in, worked out once per request."""
    return writing_language(getattr(context.get("request"), "user", None))


@register.simple_tag
def languages() -> list[tuple[str, str]]:
    """Every language a member may say their words are in."""
    return language_choices()
