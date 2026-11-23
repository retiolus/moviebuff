"""A film logged without a day: kept as given, published as a record, sorted as the oldest."""

import datetime

from django.contrib.auth.models import User
from django.db import IntegrityError, transaction
from django.test import TestCase
from django.urls import reverse
from django.utils import timezone

from moviebuff.export_letterboxd import letterboxd_files
from moviebuff.shelves import watched_cards
from moviebuff.viewing_dates import Precision, start_of
from movies.models import Watched
from movies.selectors import movie_history
from movies.tests.test_logging import complete_movie
from users.models import UserProfile


class LoggingWithoutADayTests(TestCase):
    def setUp(self):
        self.movie = complete_movie()
        self.user = User.objects.create_user("viewer", password="pass-for-tests")
        self.client.force_login(self.user)

    def log(self, typed="", **more):
        self.client.post(
            reverse("add_to_watched", args=[self.movie.id]), {"watched_date": typed, **more}
        )
        return Watched.objects.get(user=self.user, movie=self.movie)

    def test_not_remembering_logs_the_viewing_without_a_date(self):
        entry = self.log()

        self.assertIsNone(entry.watched_date)
        self.assertEqual(entry.watched_precision, Precision.UNKNOWN)

    def test_an_undated_note_says_watched_and_names_no_day(self):
        note = self.log().activity.payload["object"]

        self.assertNotIn("startTime", note)
        self.assertNotIn("startTimePrecision", note)
        self.assertIn("</a>.", note["content"])
        self.assertIn("Watched", [tag["name"].lstrip("#") for tag in note["tag"][1:]])

    def test_a_year_travels_as_its_first_day_and_says_it_is_a_year(self):
        note = self.log("2015").activity.payload["object"]

        self.assertTrue(note["startTime"].startswith("2015-01-01"))
        self.assertIn("</a> in 2015.", note["content"])
        self.assertEqual(note["startTimePrecision"], "year")

    def test_a_month_says_which_month(self):
        note = self.log("March 2015").activity.payload["object"]

        self.assertTrue(note["startTime"].startswith("2015-03-01"))
        self.assertIn("</a> in March 2015.", note["content"])
        self.assertEqual(note["startTimePrecision"], "month")

    def test_filling_in_the_past_is_published_but_not_delivered(self):
        old_day = (timezone.localdate() - datetime.timedelta(days=60)).isoformat()

        for entry in (
            self.log(),
            self.log("2015"),
            self.log(old_day),
        ):
            with self.subTest(precision=entry.watched_precision, day=entry.watched_date):
                self.assertTrue(entry.activity.backfilled)
            entry.delete()

    def test_filling_in_the_past_reaches_followers_when_the_member_asks(self):
        old_day = (timezone.localdate() - datetime.timedelta(days=60)).isoformat()

        for entry in (
            self.log(announce="on"),
            self.log("2015", announce="on"),
            self.log(old_day, announce="on"),
        ):
            with self.subTest(precision=entry.watched_precision, day=entry.watched_date):
                self.assertFalse(entry.activity.backfilled)
            entry.delete()

    def test_only_a_viewing_with_nothing_published_offers_to_send_it(self):
        page = self.client.get(reverse("add_to_watched", args=[self.movie.id]))
        self.assertContains(page, 'name="announce"')
        self.assertContains(page, "data-catch-up-only")

        entry = self.log("2015")
        page = self.client.get(reverse("edit_watched", args=[entry.id]))
        self.assertNotContains(page, 'name="announce"')

    def test_a_record_already_published_stays_one_whatever_the_edit_asks(self):
        entry = self.log("2015")

        self.client.post(
            reverse("edit_watched", args=[entry.id]),
            {"watched_date": "2014", "visibility": "unlisted", "announce": "on"},
        )

        entry.refresh_from_db()
        self.assertEqual(entry.visibility, "unlisted")
        self.assertTrue(entry.activity.backfilled)

    def test_figures_are_read_in_the_members_country_not_their_language(self):
        UserProfile.objects.filter(user=self.user).update(country="FR", language="en")

        entry = self.log("12/03/2015")

        self.assertEqual(timezone.localdate(entry.watched_date), datetime.date(2015, 3, 12))

    def test_the_box_offers_today_in_figures_and_a_calendar_button(self):
        UserProfile.objects.filter(user=self.user).update(country="FR", language="en")

        page = self.client.get(reverse("add_to_watched", args=[self.movie.id]))

        self.assertContains(page, f'value="{timezone.localdate():%d/%m/%Y}"')
        self.assertContains(page, 'placeholder="dd/mm/yyyy"')
        self.assertContains(page, 'data-date-order="dmy"')
        self.assertContains(page, '<input type="hidden" name="date_order" value="dmy">')
        self.assertContains(
            page, '<button type="button" class="input-group-text date-picker-button"'
        )

    def test_last_nights_viewing_is_news(self):
        entry = self.log(timezone.localdate().isoformat())

        self.assertFalse(entry.activity.backfilled)

    def test_an_announced_viewing_moved_to_a_new_audience_is_announced_again(self):
        entry = self.log(timezone.localdate().isoformat())

        self.client.post(
            reverse("edit_watched", args=[entry.id]),
            {"watched_date": "2015", "visibility": "unlisted"},
        )

        entry.refresh_from_db()
        self.assertEqual(entry.visibility, "unlisted")
        self.assertEqual(entry.activity.type, "Create")
        self.assertFalse(entry.activity.backfilled)

    def test_the_film_page_says_the_date_is_unknown(self):
        self.log()

        response = self.client.get(reverse("movie_details", args=[self.movie.id]))

        self.assertContains(response, "date unknown")

    def test_reopening_an_undated_viewing_keeps_it_undated(self):
        entry = self.log()

        response = self.client.get(reverse("edit_watched", args=[entry.id]))

        self.assertEqual(response.context["form"].initial["watched_date"], "")


class SortingTests(TestCase):
    def setUp(self):
        self.user = User.objects.create_user("viewer", password="pass-for-tests")
        self.undated = Watched.objects.create(
            user=self.user,
            movie=complete_movie(tmdb_id=1, title="Undated"),
            watched_date=None,
            watched_precision=Precision.UNKNOWN,
        )
        self.dated = Watched.objects.create(
            user=self.user,
            movie=complete_movie(tmdb_id=2, title="Dated"),
            watched_date=start_of(datetime.date(1990, 1, 1), Precision.DAY),
        )

    def test_an_undated_film_is_the_last_on_the_watched_shelf(self):
        titles = [card["title"] for card in watched_cards(self.user)]

        self.assertEqual(titles, ["Dated", "Undated"])

    def test_an_undated_viewing_is_the_last_of_a_history(self):
        again = Watched.objects.create(
            user=self.user,
            movie=self.dated.movie,
            watched_date=None,
            watched_precision=Precision.UNKNOWN,
        )

        rows = movie_history(self.dated.movie, self.user)

        self.assertEqual([row["id"] for row in rows], [self.dated.id, again.id])

    def test_the_default_order_puts_the_undated_last(self):
        self.assertEqual(list(Watched.objects.filter(user=self.user)), [self.dated, self.undated])

    def test_a_date_and_its_precision_cannot_disagree(self):
        with self.assertRaises(IntegrityError), transaction.atomic():
            Watched.objects.create(user=self.user, movie=self.dated.movie, watched_date=None)


class LetterboxdExportTests(TestCase):
    def test_a_month_goes_over_without_a_day(self):
        user = User.objects.create_user("viewer", password="pass-for-tests")
        Watched.objects.create(
            user=user,
            movie=complete_movie(),
            watched_date=start_of(datetime.date(2015, 3, 1), Precision.MONTH),
            watched_precision=Precision.MONTH,
        )

        diary = letterboxd_files(user)["letterboxd/diary.csv"]

        self.assertNotIn("2015-03-01", diary)
