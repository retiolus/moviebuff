"""When a viewing happened, as precisely as the member remembers it.

A film seen last night has a day; one seen "sometime in 2015" has a year, and one
from a childhood nobody dates has nothing at all. Inventing a day for those is
the one thing this refuses to do, so a viewing keeps how precise its date is
beside the date itself, for a film and for a series alike.

A month or a year is stored as its first day, at local midnight, which keeps the
column sortable and filterable by year as it always was; what the precision
changes is how the date is spelled and whether it is news. A viewing with no date
sorts as the oldest of all, since "I don't remember when" nearly always means
"long ago".
"""

from __future__ import annotations

import calendar
import datetime
import re
import unicodedata
from collections.abc import Iterator
from typing import TYPE_CHECKING

from django import forms
from django.db import models
from django.db.models import F
from django.utils import timezone, translation
from django.utils.dates import MONTHS, MONTHS_3, MONTHS_ALT, MONTHS_AP
from django.utils.formats import date_format
from django.utils.translation import gettext, pgettext
from django.utils.translation import gettext_lazy as _

from .countries import DATE_ORDERS, date_order, reference_country

if TYPE_CHECKING:
    from django.contrib.auth.base_user import AbstractBaseUser
    from django.contrib.auth.models import AnonymousUser


class Precision(models.TextChoices):
    DAY = "day", _("On a day")
    MONTH = "month", _("In a month")
    YEAR = "year", _("In a year")
    UNKNOWN = "unknown", _("I don't remember")


# A viewing older than this, or not dated to the day, is a member filling in their
# past rather than telling anybody what they watched: it is written as a record,
# served on their page and in their outbox, and delivered to nobody — see
# :func:`is_news`. Thirty days, so last month's cinema trip still counts as news.
NEWS_WINDOW = datetime.timedelta(days=30)

# The first year anything was filmed, so a typo cannot date a viewing to year 15.
EARLIEST_YEAR = 1878

# What a viewing with no date sorts as wherever the sorting happens in Python.
UNDATED = datetime.datetime.min.replace(tzinfo=datetime.UTC)

# Newest first with the undated at the bottom, and oldest first with them at the
# top: PostgreSQL puts nulls the other way round in both directions.
NEWEST_FIRST = (F("watched_date").desc(nulls_last=True), "-pk")
OLDEST_FIRST = (F("watched_date").asc(nulls_first=True), "pk")


def precision_field() -> models.CharField:
    """The column a viewing keeps how precise its date is in."""
    return models.CharField(
        max_length=7, choices=Precision.choices, default=Precision.DAY, db_default=Precision.DAY
    )


def dated_as_precise(prefix: str) -> models.CheckConstraint:
    """The constraint that keeps a date and its precision saying the same thing."""
    undated = models.Q(watched_date__isnull=True, watched_precision=Precision.UNKNOWN)
    dated = models.Q(watched_date__isnull=False) & ~models.Q(watched_precision=Precision.UNKNOWN)
    return models.CheckConstraint(condition=undated | dated, name=f"{prefix}_dated_as_precise")


def recency(moment: datetime.datetime | None) -> datetime.datetime:
    """Sort key for a viewing's date in Python, the undated as the oldest."""
    return moment if moment is not None else UNDATED


def is_catch_up(moment: datetime.datetime | None, precision: str, now=None) -> bool:
    """Whether a viewing fills in the member's past rather than being news."""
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
    """Whether a viewing written now goes to the member's followers or is only published.

    News is a viewing of today, or of a day this last month; anything older or less
    precise fills in the member's past and is published all the same — on their
    page, in their outbox, to the audience they chose — but delivered to nobody,
    so filling in years of history does not land in every follower's timeline at
    once. ``announce`` is the member asking for a viewing of their past to reach
    their followers all the same, and a ``review`` written now is news whatever day
    it is about.
    """
    return announce or bool(review) or not is_catch_up(moment, precision)


def local_day(moment: datetime.date) -> datetime.date:
    """The member's day for a stored instant; a peer's note may give a bare day."""
    if isinstance(moment, datetime.datetime):
        return timezone.localdate(moment)
    return moment


def spelled(moment: datetime.date | None, precision: str) -> str:
    """The date as a reader here sees it, no more precise than it was given."""
    if moment is None or precision == Precision.UNKNOWN:
        return ""
    day = local_day(moment)
    if precision == Precision.YEAR:
        return str(day.year)
    if precision == Precision.MONTH:
        return date_format(day, "YEAR_MONTH_FORMAT")
    return date_format(day)


def in_figures(moment: datetime.date | None, precision: str, order: str) -> str:
    """The date as the member types it: figures and slashes, in their country's ``order``.

    "13/11/2026", "11/2026" and "2026" where the day comes first; the box reads
    back exactly what it is filled with.
    """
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
    """The order ``reader`` writes a date in: their country's, else their language's."""
    profile = getattr(reader, "userprofile", None)
    return date_order(reference_country(profile, translation.get_language()))


def on_the_wire(moment: datetime.date | None, precision: str) -> str:
    """The date as a note's sentence says it, in English like the rest of it.

    ``startTime`` carries a day whatever the precision, the first of the month or
    the year, so the sentence is where a reader elsewhere learns that the day is
    not one.
    """
    if moment is None or precision == Precision.UNKNOWN:
        return ""
    day = local_day(moment)
    if precision == Precision.YEAR:
        return f"in {day.year}"
    if precision == Precision.MONTH:
        return f"in {calendar.month_name[day.month]} {day.year}"
    return f"on {day.isoformat()}"


def start_of(day: datetime.date, precision: str) -> datetime.datetime:
    """The instant a viewing dated ``day`` at ``precision`` is stored at."""
    if precision == Precision.YEAR:
        day = day.replace(month=1, day=1)
    elif precision == Precision.MONTH:
        day = day.replace(day=1)
    return timezone.make_aware(datetime.datetime.combine(day, datetime.time()))


def last_moment_of(moment: datetime.datetime, precision: str) -> datetime.datetime:
    """The latest instant a date at ``precision`` may stand for, and never later than now.

    What a viewing "in 2015" can speak for is everything out by the end of 2015.
    """
    day = local_day(moment)
    if precision == Precision.YEAR:
        day = day.replace(month=12, day=31)
    elif precision == Precision.MONTH:
        day = day.replace(day=calendar.monthrange(day.year, day.month)[1])
    else:
        return moment
    end = timezone.make_aware(datetime.datetime.combine(day, datetime.time.max))
    return min(end, timezone.now())


UNREADABLE = _("This date could not be read.")
STILL_TO_COME = _("That date is in the future.")


# Words a typed date may carry around its parts: "the 1st of March", "le 1er mars".
_FILLER = {"st", "nd", "rd", "th", "er", "the", "of", "on", "in", "le", "de", "en"}


def _folded(text: str) -> str:
    """Lower case, no accents and no full stops, so "Févr." and "fevr" are one word."""
    bare = unicodedata.normalize("NFKD", text)
    return "".join(c for c in bare if not unicodedata.combining(c)).lower().replace(".", "")


def _month_numbers() -> dict[str, int]:
    """Every spelling of a month the reader may type: their language's, and English."""
    numbers = {}
    for language in {translation.get_language() or "en", "en"}:
        with translation.override(language):
            for table in (MONTHS, MONTHS_3, MONTHS_AP, MONTHS_ALT):
                numbers.update({_folded(str(name)): number for number, name in table.items()})
    return numbers


def _day_patterns(order: str) -> Iterator[str]:
    """Every way of writing a whole day in figures in ``order``, ISO's first.

    A two-digit year is read only where the year comes last: put first, "13/11/26"
    would be the 26th of November 2013 to a reader who meant 2026.
    """
    yield "%Y-%m-%d"
    for year in ("%Y",) if order.startswith("y") else ("%Y", "%y"):
        fields = {"d": "%d", "m": "%m", "y": year}
        for separator in "/.-":
            yield separator.join(fields[letter] for letter in order)


def read_date(text: str, *, order: str) -> tuple[datetime.date | None, str]:
    """Read a typed date as precisely as it was typed: a day, a month, a year, or nothing.

    Figures are read in the member's ``order``, so "12/03/2015" is the 12th of
    March in France and the 3rd of December in the United States. Takes what
    the box is filled with ("13/11/2026", "11/2026", "2015"), a month in words
    ("March 2015", "10 février 2015", which pages drawn before held), and the
    ISO day the calendar of such a page sends. Raises
    :class:`~django.forms.ValidationError`.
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
    """Whether a date at ``precision`` has not begun yet, today being the member's day."""
    today = timezone.localdate()
    if precision == Precision.YEAR:
        return day.year > today.year
    if precision == Precision.MONTH:
        return (day.year, day.month) > (today.year, today.month)
    return day > today


class ViewingDateForm(forms.Form):
    """The "when" of a log form: one date, as much of it as the member remembers.

    One box, filled with today for a new viewing, beside a calendar. Typing a
    month and a year, or only a year, or emptying the box is the whole of saying
    how precise the date is: there is nothing else to answer.

    The box speaks figures in the order of ``reader``'s country, the one they
    write dates in, whatever language they read the site in. The page posts the
    order it was drawn in back, and that is the one read: "08/11/2026" filled in
    month first means August, even if the member has switched to a day-first
    country in another tab since.

    It writes ``watched_date`` and ``watched_precision`` onto the instance of a
    ModelForm, and leaves both in ``cleaned_data`` for a plain form. ``logged``
    says a plain form's viewing is already on the books, its date given in
    ``initial``; a ModelForm reads its instance.

    A date still to come is refused. No time is ever asked: today is stored at the
    moment the form is sent, which orders the member's evening and their feed, and
    any other day as that day alone. A viewing already on the books keeps the
    moment it holds while its day does not change.
    """

    # Named as the date box was before it took text, so a page drawn back then —
    # the installed app's cache keeps such pages — still logs the day it sends.
    watched_date = forms.CharField(
        label=_("Watched on"),
        required=False,
        max_length=40,
        widget=forms.TextInput(
            attrs={"class": "form-control", "autocomplete": "off", "spellcheck": "false"}
        ),
    )

    # Drawn only while the date typed makes a catch-up, and read only then.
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
            # Only a viewing logged now is the member's to send: one on the books
            # may have come from an import, or ridden silently under another.
            del self.fields["announce"]
        drawn = self.data.get("date_order") if self.is_bound else None
        self.date_order = drawn if drawn in DATE_ORDERS else figures_order(reader)
        self._explain_the_box()
        moment, precision = self.held_date = self._held()
        # A ModelForm seeds self.initial from the instance and prefers it over a
        # field's own initial, so the box is filled here, in local time.
        if moment is None and precision != Precision.UNKNOWN:
            moment = timezone.now()
        self.initial["watched_date"] = in_figures(moment, precision, self.date_order)

    def _explain_the_box(self) -> None:
        """The pattern an empty box shows, and the line under it: today, as each precision."""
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

    def _held(self) -> tuple[datetime.datetime | None, str]:
        """The date already on the viewing, from the instance or from ``initial``.

        Nothing held yet is today, to the day, unless the view proposes a day
        on the new viewing: the form is most often opened straight after
        watching.
        """
        instance = getattr(self, "instance", None)
        if instance is not None:
            return instance.watched_date, instance.watched_precision
        if "watched_precision" not in self.initial:
            return None, Precision.DAY
        return self.initial.get("watched_date"), self.initial["watched_precision"]

    @property
    def today(self) -> str:
        """The last day the calendar offers: nothing still to come was watched."""
        return timezone.localdate().isoformat()

    @property
    def news_after(self) -> str:
        """The last day a viewing is a catch-up on, which the page's script compares with."""
        return timezone.localdate(timezone.now() - NEWS_WINDOW).isoformat()

    def clean_watched_date(self):
        return read_date(self.cleaned_data.get("watched_date") or "", order=self.date_order)

    def clean(self):
        cleaned = super().clean()
        if "watched_date" in self.errors:
            return cleaned
        day, precision = cleaned["watched_date"]
        if day is not None and is_still_to_come(day, precision):
            self.add_error("watched_date", STILL_TO_COME)
            return cleaned
        moment = self._stored_at(day) if precision == Precision.DAY else None
        if day is not None and moment is None:
            moment = start_of(day, precision)
        cleaned["watched_date"], cleaned["watched_precision"] = moment, precision
        instance = getattr(self, "instance", None)
        if instance is not None:
            instance.watched_date, instance.watched_precision = moment, precision
        return cleaned

    def _stored_at(self, day: datetime.date) -> datetime.datetime:
        """The instant to keep for a day: today now, another day as the day alone.

        A viewing on the books whose day is not being changed keeps its own
        moment, so saving it untouched moves nothing; so does a day the page
        proposed from what the member watched, such as the evening a season's
        last episode was ticked. Today proposed is today as it is sent.
        """
        held, precision = self.held_date
        today = timezone.localdate()
        kept = held is not None and precision == Precision.DAY and timezone.localdate(held) == day
        if kept and (self.logged or day != today):
            return held
        if day == today:
            return timezone.now()
        return start_of(day, Precision.DAY)
