"""The language a member's words are labelled with, for the forms written by hand."""

from django import template

from moviebuff.languages import language_choices
from moviebuff.reviews import writing_language

register = template.Library()


@register.simple_tag(takes_context=True)
def offered_language(context) -> str:
    """The language the reader's next words are offered in, worked out once a request."""
    request = context.get("request")
    user = getattr(request, "user", None)
    if user is None or not user.is_authenticated:
        return ""
    if not hasattr(request, "offered_language"):
        request.offered_language = writing_language(user)
    return request.offered_language


@register.simple_tag
def languages() -> list[tuple[str, str]]:
    """Every language a member may say their words are in."""
    return language_choices()
