"""Where a long text folds: the head a reader sees before Read more."""

import html
import re

from django import template
from django.utils.text import Truncator

register = template.Library()

# A tag parts two words as a space would: "line<br>next" is two words, not one.
_TAG = re.compile(r"<[^>]*>")


@register.filter(is_safe=True)
def head_of(body: str, length: int) -> str:
    """Return the start of ``body`` shown before Read more, or ``""`` when it fits in ``length``.

    Counted in characters, so a text without spaces folds; cut after a word where there are any.
    """
    words = html.unescape(_TAG.sub(" ", str(body))).split()
    if len(" ".join(words)) <= length:
        return ""
    shown = len(" ".join(words)[:length].split())
    head = Truncator(body).words(shown, html=True, truncate=" …")
    if head == str(body):
        return Truncator(body).chars(length, html=True)
    return head
