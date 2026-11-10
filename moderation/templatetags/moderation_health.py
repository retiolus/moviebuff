"""How the health page says a length of time."""

from datetime import timedelta

from django import template
from django.utils import timezone
from django.utils.timesince import timesince
from django.utils.translation import ngettext

register = template.Library()


@register.filter
def duration(span: timedelta | None) -> str:
    """Say a length of time in words, in the reader's language: ``30 seconds``, ``1 day``.

    ``timesince`` has no unit under a minute, which is where the schedule's fastest
    tasks run.
    """
    if span is None:
        return ""
    seconds = round(span.total_seconds())
    if seconds < 60:
        return ngettext("%(count)d second", "%(count)d seconds", seconds) % {"count": seconds}
    now = timezone.now()
    return timesince(now - span, now)
