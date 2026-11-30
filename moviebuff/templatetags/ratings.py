"""How a rating is drawn and rounded, for a film and a series alike."""

import math
from decimal import ROUND_HALF_UP, Decimal

from django import template

register = template.Library()

STAR_COUNT = 5


def half_up(value, places="0.1"):
    """Round the way ``floatformat`` does (half up), so a figure and its label agree."""
    return Decimal(repr(float(value))).quantize(Decimal(places), rounding=ROUND_HALF_UP)


@register.inclusion_tag("moviebuff/components/stars.html")
def stars(rating, out_of=STAR_COUNT):
    if rating is None:
        return {"icons": [], "rating": None}
    scaled = min(max(float(rating) * STAR_COUNT / out_of, 0.0), float(STAR_COUNT))
    # Round down: a drawn star must never claim more than the rating gives.
    full, half = divmod(math.floor(scaled * 2), 2)
    icons = ["star-fill"] * full + ["star-half"] * half
    icons += ["star"] * (STAR_COUNT - len(icons))
    # The spoken value is rounded like the printed figure: ``round`` goes to even, the filter up.
    return {"icons": icons, "rating": half_up(scaled)}
