"""Presentation helpers for movie data."""

from django import template

register = template.Library()


@register.inclusion_tag("movies/components/runtime.html")
def runtime(minutes):
    """Split a length in minutes into the hours and minutes it is read as.

    The splitting is arithmetic and the spelling is not: an hour and a half is
    "1h 30m" in one language and "1 h 30" in another, so the two numbers are
    handed to a template where a catalogue can put them in the right order with
    the right marks between them.
    """
    try:
        total = int(minutes)
    except (TypeError, ValueError):
        total = 0
    return {"hours": total // 60, "minutes": total % 60}
