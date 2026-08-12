"""Presentation helpers for movie data."""

import math

from django import template

register = template.Library()

STAR_COUNT = 5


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
