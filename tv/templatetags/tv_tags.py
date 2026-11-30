"""Presentation helpers for TV data."""

from django import template

from fedi.services.tv import SPELLED_OUT_SPANS, episode_labels

register = template.Library()


@register.simple_tag
def episode_span(spans):
    """Say which episodes a sitting covered, as untranslated notation like "S03E06–E07".

    :func:`fedi.services.tv.episode_labels` settles the stretches, so card and note agree.
    """
    if not spans or len(spans) > SPELLED_OUT_SPANS:
        return ""
    said = [
        label["first"] if label["shape"] == "one" else f"{label['first']}–{label['last']}"
        for label in episode_labels(spans)
    ]
    return ", ".join(said)
