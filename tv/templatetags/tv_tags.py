"""Presentation helpers for TV data."""

import math

from django import template

from fedi.services.tv import SPELLED_OUT_SPANS, episode_labels
from movies.templatetags.movie_tags import half_up

register = template.Library()

STAR_COUNT = 5


@register.inclusion_tag("tv/components/stars.html")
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


@register.simple_tag
def episode_span(spans):
    """Say which episodes a sitting covered.

    A notation and not a sentence, so nothing here is translated: "S03E06–E07"
    reads the same in every language the site speaks, and it is the spelling an
    episode already carries everywhere else on a card.

    The stretches and the cut past which they stop being spelled out are the
    note's own — :func:`fedi.services.tv.episode_labels` settles both — so a card
    drawn here, a card drawn from a peer's note and the sentence the note
    publishes all say the one thing.
    """
    if not spans or len(spans) > SPELLED_OUT_SPANS:
        return ""
    said = [
        label["first"] if label["shape"] == "one" else f"{label['first']}–{label['last']}"
        for label in episode_labels(spans)
    ]
    return ", ".join(said)
