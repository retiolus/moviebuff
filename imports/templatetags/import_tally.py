"""Where an open import stands, in one line."""

from django import template
from django.utils.html import format_html, format_html_join
from django.utils.translation import ngettext

register = template.Library()


@register.simple_tag
def import_tally(
    imported: int, ready: int, to_check: int, set_aside: int, *, linked: bool = False
) -> str:
    """Return the counts an open import shows, the empty ones left out.

    ``linked`` makes the ready and the to-check counts lead to their part of the review.
    """
    parts = (
        (ngettext("%(counter)s imported", "%(counter)s imported", imported), imported, ""),
        (ngettext("%(counter)s ready", "%(counter)s ready", ready), ready, "#import-ready"),
        (
            ngettext("%(counter)s to check", "%(counter)s to check", to_check),
            to_check,
            "#import-doubtful",
        ),
        (ngettext("%(counter)s left out", "%(counter)s left out", set_aside), set_aside, ""),
    )
    shown = []
    for part, count, anchor in parts:
        if not count:
            continue
        text = part % {"counter": count}
        shown.append(
            format_html('<a href="{}">{}</a>', anchor, text) if linked and anchor else text
        )
    return format_html_join(" · ", "{}", ((part,) for part in shown))
