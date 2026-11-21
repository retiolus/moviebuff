"""Presentation helpers for TV data."""

from django import template

from fedi.services.tv import SPELLED_OUT_SPANS, episode_labels

register = template.Library()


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
