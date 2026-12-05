"""What other apps' pages draw of a member's recap, so that none of them imports this app."""

from django import template
from django.utils import timezone

from recap.guests import offered_year
from recap.selectors import recap_ready as ready
from users.guests import door_open

register = template.Library()


@register.simple_tag(takes_context=True)
def recap_ready(context) -> dict | None:
    """The year whose recap the reader can make and a few of its posters, or ``None``."""
    return ready(context["request"].user, timezone.localdate())


@register.simple_tag
def guest_recap_year() -> int | None:
    """The year a visitor may see the recap of before signing up, or ``None``."""
    return offered_year(timezone.localdate()) if door_open() else None
