"""Presentation helpers for movie data."""

import math

from django import template

register = template.Library()

STAR_COUNT = 5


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


@register.inclusion_tag("movies/components/stars.html")
def stars(rating, out_of=STAR_COUNT):
    """Render ``rating`` as filled, half and empty stars on a five star scale."""
    if rating is None:
        return {"icons": [], "rating": None}
    scaled = min(max(float(rating) * STAR_COUNT / out_of, 0.0), float(STAR_COUNT))
    # Round down: a drawn star must never claim more than the rating gives.
    full, half = divmod(math.floor(scaled * 2), 2)
    icons = ["star-fill"] * full + ["star-half"] * half
    icons += ["star"] * (STAR_COUNT - len(icons))
    # The spoken value is the real one, not the one the stars had to round to.
    return {"icons": icons, "rating": round(scaled, 1)}
