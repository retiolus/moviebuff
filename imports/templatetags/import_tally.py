"""Where an open import stands, in one line."""

from django import template
from django.utils.translation import ngettext

register = template.Library()


@register.simple_tag
def import_tally(imported: int, ready: int, to_check: int, set_aside: int) -> str:
    """Return the counts an open import shows, the empty ones left out."""
    parts = (
        ngettext("%(counter)s imported", "%(counter)s imported", imported),
        ngettext("%(counter)s ready", "%(counter)s ready", ready),
        ngettext("%(counter)s to check", "%(counter)s to check", to_check),
        ngettext("%(counter)s left out", "%(counter)s left out", set_aside),
    )
    counts = (imported, ready, to_check, set_aside)
    return " · ".join(
        part % {"counter": count} for part, count in zip(parts, counts, strict=True) if count
    )
