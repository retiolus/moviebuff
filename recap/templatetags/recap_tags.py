"""What other apps' pages draw of a member's recap, so that none of them imports this app."""

from django import template
from django.utils import timezone

from recap.selectors import recap_ready as ready

register = template.Library()


@register.simple_tag(takes_context=True)
def recap_ready(context) -> dict | None:
    """The year whose recap the reader can make and a few of its posters, or ``None``."""
    return ready(context["request"].user, timezone.localdate())
