"""A viewing's date at the precision the member gave it: stored, spelled, judged."""

import datetime
import os
import re
from pathlib import Path
from types import SimpleNamespace

from django.core.exceptions import ValidationError
from django.template import Context, Template
from django.test import SimpleTestCase, override_settings
from django.utils import timezone, translation

from moviebuff.viewing_dates import (
    Precision,
    ViewingDateForm,
    in_figures,
    is_catch_up,
    last_moment_of,
    on_the_wire,
    read_date,
    recency,
    spelled,
    start_of,
)


def at(day: str) -> datetime.datetime:
    return start_of(datetime.date.fromisoformat(day), Precision.DAY)


def living_in(country: str) -> SimpleNamespace:
    """A member who chose ``country`` in their settings."""
    return SimpleNamespace(userprofile=SimpleNamespace(country=country))


class StoringTests(SimpleTestCase):
    def test_a_month_or_a_year_is_kept_as_its_first_day(self):
        day = datetime.date(2015, 3, 12)

        self.assertEqual(
            timezone.localdate(start_of(day, Precision.MONTH)), datetime.date(2015, 3, 1)
        )
        self.assertEqual(
            timezone.localdate(start_of(day, Precision.YEAR)), datetime.date(2015, 1, 1)
        )

    def test_a_month_speaks_for_its_last_day_and_never_for_tomorrow(self):
        self.assertEqual(
            timezone.localdate(last_moment_of(at("2015-02-01"), Precision.MONTH)),
            datetime.date(2015, 2, 28),
        )
        this_year = start_of(timezone.localdate(), Precision.YEAR)
        self.assertLessEqual(last_moment_of(this_year, Precision.YEAR), timezone.now())

    def test_an_undated_viewing_sorts_as_the_oldest(self):
        self.assertLess(recency(None), recency(at("1900-01-01")))


class NewsOrRecordTests(SimpleTestCase):
    def test_a_recent_day_is_news(self):
        self.assertFalse(is_catch_up(timezone.now() - datetime.timedelta(days=29), Precision.DAY))

    def test_a_day_past_thirty_days_is_a_record(self):
        self.assertTrue(is_catch_up(timezone.now() - datetime.timedelta(days=31), Precision.DAY))

    def test_a_rough_or_missing_date_is_a_record_however_recent(self):
        self.assertTrue(is_catch_up(timezone.now(), Precision.MONTH))
        self.assertTrue(is_catch_up(timezone.now(), Precision.YEAR))
        self.assertTrue(is_catch_up(None, Precision.UNKNOWN))


class SpellingTests(SimpleTestCase):
    def test_the_note_says_no_more_than_was_given(self):
        moment = at("2015-03-12")

        self.assertEqual(on_the_wire(moment, Precision.DAY), "on 2015-03-12")
        self.assertEqual(on_the_wire(at("2015-03-01"), Precision.MONTH), "in March 2015")
        self.assertEqual(on_the_wire(at("2015-01-01"), Precision.YEAR), "in 2015")
        self.assertEqual(on_the_wire(None, Precision.UNKNOWN), "")

    def test_the_page_spells_it_in_the_readers_language(self):
        with translation.override("fr"):
            self.assertEqual(spelled(at("2015-03-01"), Precision.MONTH).lower(), "mars 2015")
            self.assertEqual(spelled(at("2015-01-01"), Precision.YEAR), "2015")

    def test_the_box_is_filled_in_figures_in_the_countrys_order(self):
        for order, day, month in (
            ("dmy", "05/03/2015", "03/2015"),
            ("mdy", "03/05/2015", "03/2015"),
            ("ymd", "2015/03/05", "2015/03"),
        ):
            with self.subTest(order=order):
                self.assertEqual(in_figures(at("2015-03-05"), Precision.DAY, order), day)
                self.assertEqual(in_figures(at("2015-03-01"), Precision.MONTH, order), month)
                self.assertEqual(in_figures(at("2015-01-01"), Precision.YEAR, order), "2015")
                self.assertEqual(in_figures(None, Precision.UNKNOWN, order), "")

    def test_the_time_element_is_given_a_month_or_a_year(self):
        template = Template(
            "{% load viewing_dates %}{% viewing_time when precision %}|{{ when|viewing_iso:p }}"
        )

        rendered = template.render(
            Context({"when": at("2015-03-01"), "precision": "month", "p": "month"})
        )
        self.assertIn('datetime="2015-03"', rendered)
        self.assertTrue(rendered.endswith("|2015-03"))

    @override_settings(LANGUAGE_CODE="en")
    def test_an_undated_viewing_says_so_instead_of_a_blank(self):
        template = Template("{% load viewing_dates %}{% viewing_time when precision %}")

        rendered = template.render(Context({"when": None, "precision": "unknown"}))
        self.assertIn("date unknown", rendered)
        self.assertNotIn("<time", rendered)


class ReadingATypedDateTests(SimpleTestCase):
    def test_as_much_as_was_typed_and_no_more(self):
        for typed, expected in (
            ("2015-03-12", (datetime.date(2015, 3, 12), Precision.DAY)),
            ("Nov. 10, 2015", (datetime.date(2015, 11, 10), Precision.DAY)),
            ("November 10, 2015", (datetime.date(2015, 11, 10), Precision.DAY)),
            ("March 2015", (datetime.date(2015, 3, 1), Precision.MONTH)),
            ("2015-03", (datetime.date(2015, 3, 1), Precision.MONTH)),
            ("2015", (datetime.date(2015, 1, 1), Precision.YEAR)),
            ("  ", (None, Precision.UNKNOWN)),
        ):
            with self.subTest(typed=typed), translation.override("en"):
                self.assertEqual(read_date(typed, order="dmy"), expected)

    def test_figures_are_read_in_the_members_order(self):
        for order, typed, expected in (
            ("dmy", "12/03/2015", (datetime.date(2015, 3, 12), Precision.DAY)),
            ("dmy", "12.03.2015", (datetime.date(2015, 3, 12), Precision.DAY)),
            ("dmy", "12/3/15", (datetime.date(2015, 3, 12), Precision.DAY)),
            ("mdy", "12/03/2015", (datetime.date(2015, 12, 3), Precision.DAY)),
            ("ymd", "2015/03/12", (datetime.date(2015, 3, 12), Precision.DAY)),
            ("dmy", "03/2015", (datetime.date(2015, 3, 1), Precision.MONTH)),
            ("mdy", "03/2015", (datetime.date(2015, 3, 1), Precision.MONTH)),
            ("ymd", "2015/03", (datetime.date(2015, 3, 1), Precision.MONTH)),
        ):
            with self.subTest(order=order, typed=typed):
                self.assertEqual(read_date(typed, order=order), expected)

    def test_a_month_in_the_readers_own_words_is_still_read(self):
        with translation.override("fr"):
            self.assertEqual(
                read_date("10 février 2015", order="dmy"),
                (datetime.date(2015, 2, 10), Precision.DAY),
            )
            self.assertEqual(
                read_date("fév. 2015", order="dmy"), (datetime.date(2015, 2, 1), Precision.MONTH)
            )

    def test_what_cannot_be_a_date_is_refused(self):
        for typed, order in (
            ("yesterday", "dmy"),
            ("12 2015", "dmy"),
            ("March", "dmy"),
            ("30 February 2015", "dmy"),
            ("2999", "dmy"),
            ("13/11/2026", "mdy"),
            ("2026/11/13", "dmy"),
            ("13/11/2999", "dmy"),
            ("12/03/0015", "dmy"),
            ("13/11/26", "ymd"),
        ):
            with self.subTest(typed=typed, order=order), translation.override("en"):
                with self.assertRaises(ValidationError):
                    read_date(typed, order=order)


class ViewingDateFormTests(SimpleTestCase):
    def test_the_box_writes_the_date_and_how_precise_it_is(self):
        form = ViewingDateForm(data={"watched_date": "March 2015"}, reader=None)

        self.assertTrue(form.is_valid(), form.errors)
        self.assertEqual(form.cleaned_data["watched_precision"], Precision.MONTH)
        self.assertEqual(
            timezone.localdate(form.cleaned_data["watched_date"]), datetime.date(2015, 3, 1)
        )

    def test_an_empty_box_is_a_viewing_nobody_dated(self):
        form = ViewingDateForm(data={"watched_date": ""}, reader=None)

        self.assertTrue(form.is_valid(), form.errors)
        self.assertIsNone(form.cleaned_data["watched_date"])
        self.assertEqual(form.cleaned_data["watched_precision"], Precision.UNKNOWN)

    def test_a_date_still_to_come_is_an_error_beside_the_box(self):
        tomorrow = timezone.localdate() + datetime.timedelta(days=1)
        next_month = (timezone.localdate().replace(day=1) + datetime.timedelta(days=32)).replace(
            day=1
        )
        for typed in (
            tomorrow.isoformat(),
            f"{next_month:%m/%Y}",
            str(timezone.localdate().year + 1),
        ):
            with self.subTest(typed=typed), translation.override("en"):
                form = ViewingDateForm(
                    data={"watched_date": typed, "date_order": "dmy"}, reader=None
                )

                self.assertFalse(form.is_valid())
                self.assertEqual(form.errors["watched_date"], ["That date is in the future."])

    def test_today_this_month_and_this_year_are_not_to_come(self):
        today = timezone.localdate()
        for typed in (today.isoformat(), f"{today:%m/%Y}", str(today.year)):
            with self.subTest(typed=typed):
                form = ViewingDateForm(
                    data={"watched_date": typed, "date_order": "dmy"}, reader=None
                )

                self.assertTrue(form.is_valid(), form.errors)

    def test_today_is_kept_at_the_moment_it_was_logged(self):
        before = timezone.now()
        form = ViewingDateForm(data={"watched_date": timezone.localdate().isoformat()}, reader=None)

        self.assertTrue(form.is_valid(), form.errors)
        self.assertGreaterEqual(form.cleaned_data["watched_date"], before)
        self.assertLessEqual(form.cleaned_data["watched_date"], timezone.now())

    def test_another_day_is_kept_as_the_day_alone(self):
        day = timezone.localdate() - datetime.timedelta(days=3)
        form = ViewingDateForm(data={"watched_date": day.isoformat()}, reader=None)

        self.assertTrue(form.is_valid(), form.errors)
        self.assertEqual(form.cleaned_data["watched_date"], at(day.isoformat()))

    def test_a_viewing_on_the_books_keeps_its_moment_while_its_day_stays(self):
        held = at((timezone.localdate() - datetime.timedelta(days=3)).isoformat())
        held += datetime.timedelta(hours=21, minutes=30)
        moved_to = timezone.localdate() - datetime.timedelta(days=5)

        def sent(typed):
            form = ViewingDateForm(
                data={"watched_date": typed},
                initial={"watched_date": held, "watched_precision": Precision.DAY},
                reader=None,
                logged=True,
            )
            self.assertTrue(form.is_valid(), form.errors)
            return form.cleaned_data["watched_date"]

        self.assertEqual(sent(timezone.localdate(held).isoformat()), held)
        self.assertEqual(sent(moved_to.isoformat()), at(moved_to.isoformat()))

    def test_an_unreadable_date_is_an_error_beside_the_box(self):
        form = ViewingDateForm(data={"watched_date": "a while ago"}, reader=None)

        self.assertFalse(form.is_valid())
        self.assertIn("watched_date", form.errors)

    @override_settings(LANGUAGE_CODE="en")
    def test_a_new_viewing_is_offered_today(self):
        with translation.override("en"):
            form = ViewingDateForm(reader=None)

        self.assertEqual(
            read_date(form.initial["watched_date"], order=form.date_order)[0],
            timezone.localdate(),
        )

    def test_reopening_a_viewing_offers_only_what_it_holds(self):
        def reopened(moment, precision):
            with translation.override("en"):
                return ViewingDateForm(
                    initial={"watched_date": moment, "watched_precision": precision},
                    reader=living_in("FR"),
                ).initial["watched_date"]

        self.assertEqual(reopened(None, Precision.UNKNOWN), "")
        self.assertEqual(reopened(at("2015-01-01"), Precision.YEAR), "2015")
        self.assertEqual(reopened(at("2015-03-01"), Precision.MONTH), "03/2015")
        self.assertEqual(reopened(at("2015-03-12"), Precision.DAY), "12/03/2015")

    def test_a_box_is_read_in_the_order_its_page_was_drawn_in(self):
        form = ViewingDateForm(
            data={"watched_date": "08/11/2026", "date_order": "mdy"}, reader=living_in("FR")
        )

        self.assertTrue(form.is_valid(), form.errors)
        self.assertEqual(
            timezone.localdate(form.cleaned_data["watched_date"]), datetime.date(2026, 8, 11)
        )

    def test_an_order_the_page_could_not_have_drawn_is_ignored(self):
        form = ViewingDateForm(
            data={"watched_date": "08/11/2026", "date_order": "ydm"}, reader=living_in("FR")
        )

        self.assertEqual(form.date_order, "dmy")

    def test_the_order_is_the_members_country_whatever_their_language(self):
        today = timezone.localdate()
        for country, language, order, pattern in (
            ("FR", "en", "dmy", "dd/mm/yyyy"),
            ("US", "fr", "mdy", "mm/jj/aaaa"),
            ("JP", "en", "ymd", "yyyy/mm/dd"),
            ("", "fr", "dmy", "jj/mm/aaaa"),
            ("", "en", "mdy", "mm/dd/yyyy"),
        ):
            with self.subTest(country=country, language=language), translation.override(language):
                form = ViewingDateForm(reader=living_in(country))
                field = form.fields["watched_date"]

                self.assertEqual(form.date_order, order)
                self.assertEqual(form.initial["watched_date"], in_figures(today, "day", order))
                self.assertEqual(field.widget.attrs["placeholder"], pattern)

    def test_the_line_under_the_box_shows_each_precision_of_today(self):
        today = timezone.localdate()
        with translation.override("fr"):
            form = ViewingDateForm(reader=living_in("FR"))

        self.assertEqual(
            form.fields["watched_date"].help_text,
            f"{today:%d/%m/%Y}, {today:%m/%Y}, {today:%Y}, ou vide",
        )


class ReadInItsOwnZoneTests(SimpleTestCase):
    """A viewing's day is read in the zone it was dated in, never in the reader's."""

    ROOT = Path(__file__).resolve().parents[2]
    SKIPPED = {"venv", "node_modules", "static", "docs", "tests", "migrations", "jellyfin-plugin"}
    # Reading a stored ``watched_date`` in whatever zone is active, in Python or a template.
    PYTHON = re.compile(
        r"local(?:date|time)\(\s*[\w.]*watched_date\s*\)"
        r"|watched_date__(?:year|month|day|date|week|quarter)\b"
        r"|(?:Extract\w*|Trunc\w*|\.dates)\(\s*[\"'][\w]*watched_date"
    )
    TEMPLATE = re.compile(r"watched_date\s*\|\s*(?:date|time|naturalday|viewing_)")
    # Plain dates: an import item's day, and a card's, read off its note's own offset.
    PLAIN_DATES = {
        Path("imports/templates/imports/components/item_row.html"),
        Path("moviebuff/templates/moviebuff/partials/activity_card.html"),
    }

    def _sources(self):
        for folder, folders, files in os.walk(self.ROOT):
            # Pruned while walking: a virtualenv or a checkout's history is never read.
            folders[:] = [f for f in folders if not f.startswith(".") and f not in self.SKIPPED]
            for name in files:
                relative = (Path(folder) / name).relative_to(self.ROOT)
                if relative.suffix in (".py", ".html") and relative not in self.PLAIN_DATES:
                    yield relative, (self.ROOT / relative).read_text(encoding="utf-8")

    def test_nothing_reads_a_viewing_s_day_in_the_active_zone(self):
        found = [
            f"{relative}:{number}"
            for relative, text in self._sources()
            for number, line in enumerate(text.splitlines(), 1)
            if (self.PYTHON if relative.suffix == ".py" else self.TEMPLATE).search(line)
        ]
        self.assertEqual(found, [])
