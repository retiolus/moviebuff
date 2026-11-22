"""The ancestors of a page, from (url, label) pairs root first; a half-empty pair is dropped."""

from django import template
from django.template import TemplateSyntaxError

register = template.Library()


@register.simple_tag
def crumbs(*pairs):
    if len(pairs) % 2:
        raise TemplateSyntaxError("crumbs takes a url and a label for each ancestor")
    return [
        {"url": url, "label": label}
        for url, label in zip(pairs[::2], pairs[1::2], strict=True)
        if url and label
    ]
