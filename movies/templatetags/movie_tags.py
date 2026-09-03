"""Presentation helpers for movie data."""

import math
from decimal import ROUND_HALF_UP, Decimal

from django import template

register = template.Library()

STAR_COUNT = 5


def half_up(value, places="0.1"):
    """Round the way ``floatformat`` does, so a figure and its label agree.

    Django's filter quantizes with ROUND_HALF_UP; Python's built-in ``round``
    goes to the even neighbour. Anywhere the two describe the same number they
    have to agree, and on an exact half they did not.
    """
    return Decimal(repr(float(value))).quantize(Decimal(places), rounding=ROUND_HALF_UP)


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
    # The spoken value is the real one, not the one the stars had to round to —
    # and rounded the way the figure printed beside it is. `round` goes to the
    # even neighbour on an exact half and `floatformat` goes up, so an average of
    # 3.25 was drawn "3.3" and read aloud "3.2": two members grading a title is
    # all it takes to land on one.
    return {"icons": icons, "rating": half_up(scaled)}
