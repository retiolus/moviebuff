"""When a viewing happened, as precisely as the member remembers it.

Stored as an instant and the zone it was dated in, whose day it is wherever it is read. A month or
year is its first day at midnight there; an undated viewing sorts oldest.
"""

from __future__ import annotations

import calendar
import datetime
import re
import unicodedata
from collections.abc import Iterator
from contextlib import contextmanager
from contextvars import ContextVar
from typing import TYPE_CHECKING

from django import forms
from django.db import models
from django.db.models import F, Func
from django.db.models.functions import Cast
from django.utils import timezone, translation
from django.utils.dates import MONTHS, MONTHS_3, MONTHS_ALT, MONTHS_AP
from django.utils.formats import date_format
from django.utils.translation import gettext, pgettext
from django.utils.translation import gettext_lazy as _

from .countries import DATE_ORDERS, date_order, reference_country
from .time_zones import active_zone_name, zone_named

if TYPE_CHECKING:
    from django.contrib.auth.base_user import AbstractBaseUser
    from django.contrib.auth.models import AnonymousUser


class Precision(models.TextChoices):
    DAY = "day", _("On a day")
    MONTH = "month", _("In a month")
    YEAR = "year", _("In a year")
    UNKNOWN = "unknown", _("I don't remember")


# A viewing older than this, or not dated to the day, is the member filling in their past: published
# but delivered to nobody (:func:`is_news`).
NEWS_WINDOW = datetime.timedelta(days=30)

# The first year anything was filmed, so a typo cannot date a viewing to year 15.
EARLIEST_YEAR = 1878

# What an undated viewing sorts as wherever Python sorts.
UNDATED = datetime.datetime.min.replace(tzinfo=datetime.UTC)

# Newest first puts the undated at the bottom and oldest first at the top: PostgreSQL puts nulls the
# other way.
NEWEST_FIRST = (F("watched_date").desc(nulls_last=True), "-pk")
OLDEST_FIRST = (F("watched_date").asc(nulls_first=True), "pk")


def precision_field() -> models.CharField:
    return models.CharField(
        max_length=7, choices=Precision.choices, default=Precision.DAY, db_default=Precision.DAY
    )


def zone_field() -> models.CharField:
    """The zone ``watched_date`` was dated in: a new row takes the one days are counted in."""
    return models.CharField(max_length=64, default=active_zone_name)


def day_in(moment: datetime.datetime | None, zone: str) -> datetime.date | None:
    """The day ``moment`` fell on in ``zone``, the zone a viewing was dated in."""
    if moment is None:
        return None
    return timezone.localdate(moment, zone_named(zone) or timezone.get_default_timezone())


class DatedViewing:
    """The calendar day of a row carrying ``watched_date`` and ``watched_zone``."""

    @property
    def watched_day(self) -> datetime.date | None:
        return day_in(self.watched_date, self.watched_zone)


def watched_day(prefix: str = "") -> Cast:
    """The day a viewing was dated to, in its own zone, computed by the database."""
    local = Func(
        F(f"{prefix}watched_zone"),
        F(f"{prefix}watched_date"),
        function="timezone",
        output_field=models.DateTimeField(),
    )
    return Cast(local, models.DateField())


def dated_as_precise(prefix: str) -> models.CheckConstraint:
    undated = models.Q(watched_date__isnull=True, watched_precision=Precision.UNKNOWN)
    dated = models.Q(watched_date__isnull=False) & ~models.Q(watched_precision=Precision.UNKNOWN)
    return models.CheckConstraint(condition=undated | dated, name=f"{prefix}_dated_as_precise")


def recency(moment: datetime.datetime | None) -> datetime.datetime:
    return moment if moment is not None else UNDATED


def is_catch_up(moment: datetime.datetime | None, precision: str, now=None) -> bool:
    if precision != Precision.DAY or moment is None:
        return True
    return moment < (now or timezone.now()) - NEWS_WINDOW


def is_news(
    moment: datetime.datetime | None,
    precision: str,
    *,
    announce: bool = False,
    review: str = "",
) -> bool:
    """Whether a viewing written today is delivered to followers, not only published.

    Older or less precise ones are delivered to nobody; ``announce`` or a ``review`` overrides.
    """
    return announce or bool(review) or not is_catch_up(moment, precision)


def local_day(moment: datetime.date) -> datetime.date:
    if isinstance(moment, datetime.datetime):
        return timezone.localdate(moment)
    return moment


def spelled(moment: datetime.date | None, precision: str) -> str:
    if moment is None or precision == Precision.UNKNOWN:
        return ""
    day = local_day(moment)
    if precision == Precision.YEAR:
        return str(day.year)
    if precision == Precision.MONTH:
        return date_format(day, "YEAR_MONTH_FORMAT")
    return date_format(day)


def in_figures(moment: datetime.date | None, precision: str, order: str) -> str:
    """The date as the member types it: figures and slashes, in their country's ``order``."""
    if moment is None or precision == Precision.UNKNOWN:
        return ""
    day = local_day(moment)
    if precision == Precision.YEAR:
        return str(day.year)
    if precision == Precision.MONTH:
        parts = {"m": f"{day.month:02d}", "y": str(day.year)}
    else:
        parts = {"d": f"{day.day:02d}", "m": f"{day.month:02d}", "y": str(day.year)}
    return "/".join(parts[letter] for letter in order if letter in parts)


def figures_order(reader: AbstractBaseUser | AnonymousUser | None) -> str:
    profile = getattr(reader, "userprofile", None)
    return date_order(reference_country(profile, translation.get_language()))


def on_the_wire(moment: datetime.date | None, precision: str) -> str:
    """The date as a note's sentence says it, in the active language.

    ``startTime`` carries a day whatever the precision: the sentence says it is not one.
    """
    if moment is None or precision == Precision.UNKNOWN:
        return ""
    day = local_day(moment)
    if precision == Precision.YEAR:
        return pgettext("note sentence", "in %(year)s") % {"year": day.year}
    if precision == Precision.MONTH:
        return pgettext("note sentence", "in %(month)s %(year)s") % {
            "month": MONTHS[day.month],
            "year": day.year,
        }
    return pgettext("note sentence", "on %(day)s") % {"day": day.isoformat()}


def start_of(day: datetime.date, precision: str) -> datetime.datetime:
    if precision == Precision.YEAR:
        day = day.replace(month=1, day=1)
    elif precision == Precision.MONTH:
        day = day.replace(day=1)
    return timezone.make_aware(datetime.datetime.combine(day, datetime.time()))


# The day the source of what is being written said it was recorded (:func:`recorded_on`).
_RECORDED_ON: ContextVar[datetime.date | None] = ContextVar("recorded_on", default=None)


@contextmanager
def recorded_on(day: datetime.date | None) -> Iterator[None]:
    """Let what is written inside say its source recorded it on ``day``, for its notes' order."""
    token = _RECORDED_ON.set(day)
    try:
        yield
    finally:
        _RECORDED_ON.reset(token)


def recorded_moment() -> datetime.datetime | None:
    """The day :func:`recorded_on` gave, as a moment never later than now, or ``None``."""
    day = _RECORDED_ON.get()
    return min(start_of(day, Precision.DAY), timezone.now()) if day is not None else None


def last_moment_of(moment: datetime.datetime, precision: str, zone: str = "") -> datetime.datetime:
    """The latest instant a date at ``precision`` may stand for, and never later than now."""
    if precision not in (Precision.YEAR, Precision.MONTH):
        return moment
    return min(end_of(moment, precision, zone), timezone.now())


def end_of(
    moment: datetime.datetime | None, precision: str, zone: str = ""
) -> datetime.datetime | None:
    """The last instant of the day, month or year a viewing is dated to in ``zone``.

    ``None`` if undated; without ``zone``, the one days are counted in.
    """
    last = _last_day(moment, precision, zone)
    if last is None:
        return None
    where = zone_named(zone) or timezone.get_current_timezone()
    return timezone.make_aware(datetime.datetime.combine(last, datetime.time.max), where)


def _last_day(moment: datetime.datetime | None, precision: str, zone: str) -> datetime.date | None:
    if moment is None:
        return None
    day = timezone.localdate(moment, zone_named(zone) or timezone.get_current_timezone())
    if precision == Precision.YEAR:
        return day.replace(month=12, day=31)
    if precision == Precision.MONTH:
        return day.replace(day=calendar.monthrange(day.year, day.month)[1])
    return day


def date_of(row) -> tuple:
    """A viewing's date as :func:`redated` compares it."""
    return row.watched_date, row.watched_precision, row.watched_zone


def redated(was: tuple | None, now: tuple) -> bool:
    """Whether a viewing is new or now names another day, month or year than ``was``.

    By period, not instant: a day-only form re-saves a timed viewing at midnight. Each is a
    :func:`date_of` triple.
    """
    return was is None or _last_day(*was) != _last_day(*now)


UNREADABLE = _("This date could not be read.")
STILL_TO_COME = _("That date is in the future.")


# Words a typed date may carry around its parts: "the 1st of March", "le 1er mars".
_FILLER = {"st", "nd", "rd", "th", "er", "the", "of", "on", "in", "le", "de", "en"}


def _folded(text: str) -> str:
    bare = unicodedata.normalize("NFKD", text)
    return "".join(c for c in bare if not unicodedata.combining(c)).lower().replace(".", "")


def _month_numbers() -> dict[str, int]:
    numbers = {}
    for language in {translation.get_language() or "en", "en"}:
        with translation.override(language):
            for table in (MONTHS, MONTHS_3, MONTHS_AP, MONTHS_ALT):
                numbers.update({_folded(str(name)): number for number, name in table.items()})
    return numbers


def _day_patterns(order: str) -> Iterator[str]:
    """Every way of writing a whole day in figures in ``order``, ISO's first.

    A two-digit year is read only where the year comes last: first, "13/11/26" would be 2013.
    """
    yield "%Y-%m-%d"
    for year in ("%Y",) if order.startswith("y") else ("%Y", "%y"):
        fields = {"d": "%d", "m": "%m", "y": year}
        for separator in "/.-":
            yield separator.join(fields[letter] for letter in order)


def read_date(text: str, *, order: str) -> tuple[datetime.date | None, str]:
    """Read a typed date as precisely as it was typed: a day, a month, a year, or nothing.

    Figures follow the member's ``order``. Raises :class:`~django.forms.ValidationError`.
    """
    text = text.strip()
    if not text:
        return None, Precision.UNKNOWN
    for pattern in _day_patterns(order):
        try:
            whole = datetime.datetime.strptime(text, pattern).date()
        except ValueError:
            continue
        _check_year(whole.year)
        return whole, Precision.DAY
    year = month = day = None
    numbers = _month_numbers()
    for word in re.findall(r"[^\W\d_]+|\d+", _folded(text)):
        if word.isdigit() and len(word) == 4 and year is None:
            year = int(word)
        elif word.isdigit() and len(word) <= 2 and day is None:
            day = int(word)
        elif word in numbers and month is None:
            month = numbers[word]
        elif word not in _FILLER:
            raise forms.ValidationError(UNREADABLE)
    # "03/2015" and "2015-03" name a month by its number.
    if month is None and day is not None and day <= 12 and re.search(r"\d[/.-]\d|\d-\d", text):
        month, day = day, None
    if year is None or (day is not None and month is None):
        raise forms.ValidationError(UNREADABLE)
    _check_year(year)
    if month is None:
        return datetime.date(year, 1, 1), Precision.YEAR
    if day is None:
        return datetime.date(year, month, 1), Precision.MONTH
    try:
        return datetime.date(year, month, day), Precision.DAY
    except ValueError as error:
        raise forms.ValidationError(_("That month has no such day.")) from error


def _check_year(year: int) -> None:
    if year < EARLIEST_YEAR:
        raise forms.ValidationError(_("That year is out of range."))
    if year > timezone.localdate().year:
        raise forms.ValidationError(STILL_TO_COME)


def is_still_to_come(day: datetime.date, precision: str) -> bool:
    today = timezone.localdate()
    if precision == Precision.YEAR:
        return day.year > today.year
    if precision == Precision.MONTH:
        return (day.year, day.month) > (today.year, today.month)
    return day > today


class ViewingDateForm(forms.Form):
    """The date of a log form: a day, a month, a year or none, refused when still to come."""

    # Named as the date box was before it took text: the installed app's cache keeps such pages.
    watched_date = forms.CharField(
        label=_("Watched on"),
        required=False,
        max_length=40,
        widget=forms.TextInput(
            attrs={"class": "form-control", "autocomplete": "off", "spellcheck": "false"}
        ),
    )

    # Drawn only while the date typed makes a catch-up.
    announce = forms.BooleanField(
        label=_("Send to my followers"),
        required=False,
        widget=forms.CheckboxInput(attrs={"class": "form-check-input"}),
    )

    def __init__(
        self,
        *args,
        reader: AbstractBaseUser | AnonymousUser | None,
        logged: bool = False,
        **kwargs,
    ) -> None:
        super().__init__(*args, **kwargs)
        self.logged = logged or bool(getattr(getattr(self, "instance", None), "pk", None))
        if self.logged:
            # Only a viewing just logged is the member's to send: one on the books may be an import.
            del self.fields["announce"]
        drawn = self.data.get("date_order") if self.is_bound else None
        self.date_order = drawn if drawn in DATE_ORDERS else figures_order(reader)
        self._explain_the_box()
        moment, precision, zone = self.held_date = self._held()
        # A ModelForm prefers the instance over a field's own initial, so the box is filled here, in
        # the zone the date was given in.
        day = day_in(moment, zone) if moment is not None else None
        if day is None and precision != Precision.UNKNOWN:
            day = timezone.localdate()
        self.initial["watched_date"] = in_figures(day, precision, self.date_order)

    def _explain_the_box(self) -> None:
        field = self.fields["watched_date"]
        letters = {
            "d": pgettext("date to type, day", "dd"),
            "m": pgettext("date to type, month", "mm"),
            "y": pgettext("date to type, year", "yyyy"),
        }
        field.widget.attrs["placeholder"] = "/".join(letters[part] for part in self.date_order)
        today = timezone.now()
        field.help_text = gettext("%(day)s, %(month)s, %(year)s, or empty") % {
            "day": in_figures(today, Precision.DAY, self.date_order),
            "month": in_figures(today, Precision.MONTH, self.date_order),
            "year": in_figures(today, Precision.YEAR, self.date_order),
        }

    def _held(self) -> tuple[datetime.datetime | None, str, str]:
        """The date already on the viewing and its zone, from the instance or ``initial``."""
        instance = getattr(self, "instance", None)
        if instance is not None:
            return instance.watched_date, instance.watched_precision, instance.watched_zone
        if "watched_precision" not in self.initial:
            return None, Precision.DAY, active_zone_name()
        zone = self.initial.get("watched_zone") or active_zone_name()
        return self.initial.get("watched_date"), self.initial["watched_precision"], zone

    @property
    def today(self) -> str:
        return timezone.localdate().isoformat()

    @property
    def news_after(self) -> str:
        return timezone.localdate(timezone.now() - NEWS_WINDOW).isoformat()

    def clean_watched_date(self):
        return read_date(self.cleaned_data.get("watched_date") or "", order=self.date_order)

    def clean(self):
        cleaned = super().clean()
        if "watched_date" in self.errors:
            return cleaned
        day, precision = cleaned["watched_date"]
        # The date held, typed again from a zone still a day behind, is not one to come.
        if (
            day is not None
            and is_still_to_come(day, precision)
            and not self._held_again(day, precision)
        ):
            self.add_error("watched_date", STILL_TO_COME)
            return cleaned
        moment, zone = self._stored_at(day, precision) if day is not None else (None, "")
        cleaned["watched_date"], cleaned["watched_precision"] = moment, precision
        cleaned["watched_zone"] = zone or active_zone_name()
        instance = getattr(self, "instance", None)
        if instance is not None:
            instance.watched_date, instance.watched_precision = moment, precision
            instance.watched_zone = cleaned["watched_zone"]
        return cleaned

    def _held_again(self, day: datetime.date, precision: str) -> bool:
        held, held_precision, zone = self.held_date
        return held is not None and held_precision == precision and day_in(held, zone) == day

    def _stored_at(self, day: datetime.date, precision: str) -> tuple[datetime.datetime, str]:
        """The moment a date typed stands for, and the zone it is read in.

        The date already held, typed again, keeps its moment and zone: it moves for no trip.
        """
        held, _precision, zone = self.held_date
        today = timezone.localdate()
        if self._held_again(day, precision) and (
            self.logged or precision != Precision.DAY or day != today
        ):
            return held, zone
        if precision == Precision.DAY and day == today:
            return timezone.now(), active_zone_name()
        return start_of(day, precision), active_zone_name()
