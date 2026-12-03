"""What other apps' pages draw of a member's recap, so that none of them imports this app."""

from django import template
from django.utils import timezone

from recap.selectors import last_year_ready as ready

register = template.Library()


@register.simple_tag(takes_context=True)
def last_year_ready(context) -> dict | None:
    """Last year and a few of its posters, once it holds enough for the reader's recap."""
    return ready(context["request"].user, timezone.localdate())
