"""When something happened: an age (``3d``) inside a week, a date after; the title has it whole."""

from django import template
from django.utils import timezone
from django.utils.formats import date_format
from django.utils.html import json_script
from django.utils.translation import pgettext

register = template.Library()

MINUTE = 60
HOUR = 60 * MINUTE
DAY = 24 * HOUR
# Past a week "23d" is arithmetic and the day it names is what was wanted.
WEEK = 7 * DAY


def units():
    """The compact units, as the reader's language writes them; the redrawing script gets them."""
    return {
        "now": pgettext("how long ago, at its shortest", "now"),
        "minute": pgettext("how long ago, at its shortest", "%(count)sm"),
        "hour": pgettext("how long ago, at its shortest", "%(count)sh"),
        "day": pgettext("how long ago, at its shortest", "%(count)sd"),
    }


def _age(seconds, words):
    if seconds < MINUTE:
        return words["now"]
    if seconds < HOUR:
        return words["minute"] % {"count": seconds // MINUTE}
    if seconds < DAY:
        return words["hour"] % {"count": seconds // HOUR}
    return words["day"] % {"count": seconds // DAY}


def _pattern(with_year):
    """Return the date format an old post is written in; a format, so each language orders it."""
    if with_year:
        # Translators: a date format. M is the short month, j the day, Y the year.
        return pgettext("the date an old post carries", "M j, Y")
    # Translators: a date format for a post from this year. M is the short month.
    return pgettext("the date an old post carries, this year", "M j")


def short_form(at, now=None):
    now = now or timezone.now()
    gap = (now - at).total_seconds()
    if gap < WEEK:
        # A peer's clock can run ahead: anything not yet past reads as just now, never "-2h".
        return _age(max(int(gap), 0), units())
    here, then = timezone.localtime(now), timezone.localtime(at)
    return date_format(then, _pattern(here.year != then.year))


@register.inclusion_tag("moviebuff/components/moment.html")
def moment(at, css_class="", full=False, href="", label=""):
    """Draw when something happened, short by default and whole on request.

    ``href`` makes it the way into the post; ``label`` is what a screen reader says it opens.
    """
    if at is None:
        return {"at": None}
    whole = date_format(timezone.localtime(at), "DATETIME_FORMAT")
    return {
        "at": at,
        "css_class": css_class,
        "mode": "full" if full else "",
        "said": whole if full else short_form(at),
        # Nothing to reveal on a hover over what it would have revealed.
        "hover": "" if full else whole,
        "href": href,
        "label": label,
    }


@register.simple_tag
def moment_units():
    return json_script(units(), element_id="moment-units")
