"""A viewing's date, written no more precisely than the member gave it.

    {% load viewing_dates %}
    <time datetime="{{ entry.watched_date|viewing_iso:entry.watched_precision }}">
      {{ entry.watched_date|viewing_date:entry.watched_precision }}
    </time>

Both are empty for a viewing nobody dated, and the template says so in its own
words: what fits after "Watched" is not what fits in a column of dates.
"""

from django import template

from moviebuff.viewing_dates import Precision, local_day, spelled

register = template.Library()


@register.filter
def viewing_date(moment, precision=Precision.DAY):
    """Spell it out: "12 March 2015", "March 2015", "2015", or nothing."""
    return spelled(moment, precision or Precision.DAY)


@register.filter
def viewing_iso(moment, precision=Precision.DAY):
    """The same date as a ``<time>`` element takes it: a day, a month or a year."""
    if moment is None or precision == Precision.UNKNOWN:
        return ""
    precision = precision or Precision.DAY
    day = local_day(moment)
    if precision == Precision.YEAR:
        return f"{day.year:04d}"
    if precision == Precision.MONTH:
        return f"{day.year:04d}-{day.month:02d}"
    return day.isoformat()


@register.inclusion_tag("moviebuff/components/viewing_time.html")
def viewing_time(moment, precision=Precision.DAY, css_class=""):
    """The date as a ``<time>`` element, or the words saying there is none."""
    return {
        "iso": viewing_iso(moment, precision),
        "spelled": viewing_date(moment, precision),
        "css_class": css_class,
    }
