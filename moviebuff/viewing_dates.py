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
from contextlib import nullcontext

from django import forms
from django.db import models
from django.db.models import F
from django.utils import formats, timezone, translation
from django.utils.dates import MONTHS, MONTHS_3, MONTHS_ALT, MONTHS_AP
from django.utils.formats import date_format
from django.utils.translation import gettext_lazy as _

from fedi.backfill import backfilling


class Precision(models.TextChoices):
    DAY = "day", _("On a day")
    MONTH = "month", _("In a month")
    YEAR = "year", _("In a year")
    UNKNOWN = "unknown", _("I don't remember")


# A viewing older than this, or not dated to the day, is a member filling in their
# past rather than telling anybody what they watched: it is written as a record,
# served on their page and in their outbox, and delivered to nobody — see
# :mod:`fedi.backfill`. Thirty days, so last month's cinema trip still counts as
# news.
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


def written_as(moment: datetime.datetime | None, precision: str, *, published=None):
    """The block a viewing is written in: as news, or as a record of the past.

    A record is published all the same — on the member's page, in their outbox,
    with the audience they chose — but delivered to nobody, so filling in years
    of history does not land in every follower's timeline at once.

    ``published`` is the note the viewing already has, if any. It decides, not
    the date: a note rewritten for a new audience is withdrawn and published
    again, and doing that as a record would take a post its followers received
    away from them with nothing in its place — or announce as news a record
    nobody was ever sent.
    """
    if published is not None:
        catch_up = published.backfilled
    else:
        catch_up = is_catch_up(moment, precision)
    return backfilling() if catch_up else nullcontext()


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


UNREADABLE = _("Write it like 12 March 2015, March 2015 or 2015, or leave it empty.")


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


def read_date(text: str) -> tuple[datetime.date | None, str]:
    """Read a typed date as precisely as it was typed: a day, a month, a year, or nothing.

    Takes what the box shows ("10 November 2026", "Nov. 10, 2026"), what people
    type ("12/03/2015", "March 2015", "2015") and the ISO day a page drawn before
    this box existed sends. Raises :class:`~django.forms.ValidationError`.
    """
    text = text.strip()
    if not text:
        return None, Precision.UNKNOWN
    for pattern in formats.get_format("DATE_INPUT_FORMATS"):
        try:
            return datetime.datetime.strptime(text, pattern).date(), Precision.DAY
        except ValueError:
            continue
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
    if not EARLIEST_YEAR <= year <= timezone.localdate().year:
        raise forms.ValidationError(_("That year is out of range."))
    if month is None:
        return datetime.date(year, 1, 1), Precision.YEAR
    if day is None:
        return datetime.date(year, month, 1), Precision.MONTH
    try:
        return datetime.date(year, month, day), Precision.DAY
    except ValueError as error:
        raise forms.ValidationError(_("That month has no such day.")) from error


class ViewingDateForm(forms.Form):
    """The "when" of a log form: one date, as much of it as the member remembers.

    One box, filled with today for a new viewing, beside a calendar. Typing a
    month and a year, or only a year, or emptying the box is the whole of saying
    how precise the date is: there is nothing else to answer.

    It writes ``watched_date`` and ``watched_precision`` onto the instance of a
    ModelForm, and leaves both in ``cleaned_data`` for a plain form.
    """

    # Named as the date box was before it took text, so a page drawn back then —
    # the installed app's cache keeps such pages — still logs the day it sends.
    watched_date = forms.CharField(
        label=_("Watched on"),
        required=False,
        max_length=40,
        help_text=_("A date, “March 2015”, “2015”, or nothing if you don't remember."),
        widget=forms.TextInput(
            attrs={"class": "form-control", "autocomplete": "off", "spellcheck": "false"}
        ),
    )

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        moment, precision = self.held_date = self._held()
        # A ModelForm seeds self.initial from the instance and prefers it over a
        # field's own initial, so the box is filled here, in local time.
        if moment is None and precision != Precision.UNKNOWN:
            moment = timezone.now()
        self.initial["watched_date"] = spelled(moment, precision)
        # What the calendar opens on: the day held, or today.
        self.calendar_day = local_day(moment or timezone.now()).isoformat()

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

    def clean_watched_date(self):
        return read_date(self.cleaned_data.get("watched_date") or "")

    def clean(self):
        cleaned = super().clean()
        if "watched_date" in self.errors:
            return cleaned
        day, precision = cleaned["watched_date"]
        moment = self._stored_at(day) if precision == Precision.DAY else None
        if day is not None and moment is None:
            moment = start_of(day, precision)
        cleaned["watched_date"], cleaned["watched_precision"] = moment, precision
        instance = getattr(self, "instance", None)
        if instance is not None:
            instance.watched_date, instance.watched_precision = moment, precision
        return cleaned

    def _stored_at(self, day: datetime.date) -> datetime.datetime:
        """The instant to keep for a day: correcting the day of an entry keeps its time.

        Never a time still to come: an evening's time carried onto today, typed
        in the morning, would date the viewing hours ahead.
        """
        held, _precision = self.held_date
        if held is None:
            return start_of(day, Precision.DAY)
        kept = timezone.make_aware(datetime.datetime.combine(day, timezone.localtime(held).time()))
        return min(kept, max(start_of(day, Precision.DAY), timezone.now()))
