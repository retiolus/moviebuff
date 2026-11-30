"""A viewing's date, written no more precisely than the member gave it; empty when undated."""

from django import template

from moviebuff.viewing_dates import Precision, local_day, spelled

register = template.Library()


@register.filter
def viewing_date(moment, precision=Precision.DAY):
    return spelled(moment, precision or Precision.DAY)


@register.filter
def viewing_iso(moment, precision=Precision.DAY):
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
    return {
        "iso": viewing_iso(moment, precision),
        "spelled": viewing_date(moment, precision),
        "css_class": css_class,
    }
