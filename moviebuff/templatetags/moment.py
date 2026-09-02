"""When something happened, in the length the line has room for.

    {% load moment %}
    {% moment card.created "activity-when" %}
    {% moment card.created full=True %}

A feed is a column of moments and most of them are recent. Written out in full,
every one of them costs the same width as the sentence it ends — on a phone the
date took a third of the line, and the byline it belonged to broke into five.
An age is short because it drops what the reader already knows: this week, this
year, roughly now.

So the short form is an age while an age still means something, and a date once
it stops. A week is the turn: inside it people count in days and "3d" is read at
a glance; past it "23d" is arithmetic, and the day it names is what was wanted
all along. The year is dropped for the year we are in, because it is the one
year a reader never has to be told.

Nothing is lost by shortening it. The whole moment stays on the element as its
title, so a hover gives back the hour and the timezone, and the post's own page
prints it in full under the words — that is the page somebody opens when the
exact moment is the thing they came for.

The age is the same number everywhere on earth, so this server can render it and
be right for every reader. Only the date branch is written in a timezone, and
only that branch is corrected by `local_time.js` — which also redraws the ages
as the page sits open, so a feed left up for an hour does not keep saying "3m".
"""

from django import template
from django.utils import timezone
from django.utils.formats import date_format
from django.utils.html import json_script
from django.utils.translation import pgettext

register = template.Library()

MINUTE = 60
HOUR = 60 * MINUTE
DAY = 24 * HOUR
# Where counting in days stops paying: past a week the number is bigger than the
# date it stands for, and the reader has to work back to a day either way.
WEEK = 7 * DAY


def units():
    """The compact units, as the reader's language writes them.

    Handed to the browser as well, which redraws these same ages from the
    reader's own clock and cannot guess the words.
    """
    return {
        "now": pgettext("how long ago, at its shortest", "now"),
        "minute": pgettext("how long ago, at its shortest", "%(count)sm"),
        "hour": pgettext("how long ago, at its shortest", "%(count)sh"),
        "day": pgettext("how long ago, at its shortest", "%(count)sd"),
    }


def _age(seconds, words):
    """Return how long ago, in the one unit worth naming."""
    if seconds < MINUTE:
        return words["now"]
    if seconds < HOUR:
        return words["minute"] % {"count": seconds // MINUTE}
    if seconds < DAY:
        return words["hour"] % {"count": seconds // HOUR}
    return words["day"] % {"count": seconds // DAY}


def _pattern(with_year):
    """Return the date format an old post is written in.

    A date format and not a date: where the day falls against the month is
    something each language settles for itself, and this is the string that
    lets it. The month is abbreviated because this sits at the end of a line
    that already holds a name and a sentence.
    """
    if with_year:
        # Translators: a date format. M is the short month, j the day, Y the year.
        return pgettext("the date an old post carries", "M j, Y")
    # Translators: a date format for a post from this year. M is the short month.
    return pgettext("the date an old post carries, this year", "M j")


def short_form(at, now=None):
    """Return the moment as a feed writes it: an age, or a date."""
    now = now or timezone.now()
    gap = (now - at).total_seconds()
    if gap < WEEK:
        # A peer's clock can run ahead of ours, and an age of "-2h" is nobody's
        # fault and reads as a bug. Anything not yet past reads as just now.
        return _age(max(int(gap), 0), units())
    here, then = timezone.localtime(now), timezone.localtime(at)
    return date_format(then, _pattern(here.year != then.year))


@register.inclusion_tag("moviebuff/components/moment.html")
def moment(at, css_class="", full=False, href="", label=""):
    """Draw when something happened, short by default and whole on request.

    ``href`` makes it the way into whatever it dates. On a card that is the post
    itself, which every other route to leads through a menu: the moment is the
    one thing on a card that names a single post and nothing else, and on every
    site of this kind it is what a reader clicks to open one. ``label`` is what
    a reader who cannot see it is told the link opens, because "3d" on its own
    says nothing about where it goes.
    """
    if at is None:
        return {"at": None}
    whole = date_format(timezone.localtime(at), "DATETIME_FORMAT")
    return {
        "at": at,
        "css_class": css_class,
        "mode": "full" if full else "",
        "said": whole if full else short_form(at),
        # Nothing to reveal on a hover over the thing it would have revealed.
        "hover": "" if full else whole,
        "href": href,
        "label": label,
    }


@register.simple_tag
def moment_units():
    """Hand the compact units to the script that redraws them."""
    return json_script(units(), element_id="moment-units")
