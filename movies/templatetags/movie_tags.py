"""Presentation helpers for movie data."""

from django import template

register = template.Library()


@register.inclusion_tag("movies/components/runtime.html")
def runtime(minutes):
    """Split a length in minutes into hours and minutes: a template orders them per language."""
    try:
        total = int(minutes)
    except (TypeError, ValueError):
        total = 0
    return {"hours": total // 60, "minutes": total % 60}
