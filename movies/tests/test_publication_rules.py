"""What a film entry publishes, by the rules a member's posts follow.

Sent or only published is decided when the post is first written: news is sent, a
record of the past is published without sending — except words written as a
review, which are news whenever they are written. A correction follows the post
it corrects. Leaving a shelf is said once, only about a post that stands, and for
a viewing only once no other viewing of the film is left.
"""

import datetime

from django.contrib.auth.models import User
from django.test import TestCase, override_settings
from django.urls import reverse
from django.utils import timezone

from fedi.models import FediActivity
from moviebuff.shelf_rows import CORRECTION_WINDOW
from moviebuff.viewing_dates import Precision
from movies.entries import (
    log_viewing,
    remove_viewing,
    shelve_movie,
    unshelve_movie,
)
from movies.models import Watched, WatchedRemoval
from movies.tests.test_logging import complete_movie

LONG_AGO = datetime.datetime(2010, 5, 4, tzinfo=datetime.UTC)


@override_settings(ACTIVITYPUB_ENABLED=True, ACTIVITYPUB_DOMAIN="https://example.com")
class SentOrPublishedTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        cls.movie = complete_movie()
        cls.movie.refresh_from_db()
        cls.user = User.objects.create_user("viewer", password="pass-for-tests")

    def log(self, entry=None, *, day=LONG_AGO, rating=None, review="", announce=False):
        entry = entry or Watched(user=self.user, movie=self.movie)
        return log_viewing(
            self.user,
            entry,
            watched_date=day,
            watched_precision=Precision.DAY,
            rating=rating,
            review=review,
            spoiler=False,
            visibility="public",
            announce=announce,
        )

    def sent(self, entry):
        entry.refresh_from_db()
        return not entry.activity.backfilled

    def test_a_viewing_of_long_ago_is_published_without_sending(self):
        self.assertFalse(self.sent(self.log()))

    def test_a_viewing_of_long_ago_with_a_review_written_is_sent(self):
        self.assertTrue(self.sent(self.log(review="Still holds up.")))

    def test_a_review_added_to_a_viewing_never_sent_sends_it(self):
        entry = self.log()

        self.log(entry, review="Better than I remembered.")

        self.assertTrue(self.sent(entry))
        self.assertEqual(entry.activity.type, "Update")

    def test_a_review_edited_is_sent_again(self):
        entry = self.log(review="Fine.")
        FediActivity.objects.filter(pk=entry.activity_id).update(backfilled=True)
        entry.refresh_from_db()

        self.log(entry, review="Fine, and more.")

        self.assertTrue(self.sent(entry))

    def test_a_rating_alone_follows_the_post_it_corrects(self):
        entry = self.log()

        self.log(entry, rating=4.0)

        self.assertFalse(self.sent(entry))

    def test_a_grade_given_with_a_rewatch_lands_on_the_first_and_its_review_is_sent(self):
        first = self.log()

        self.log(day=timezone.now(), rating=4.5, review="Second time is better.")

        first.refresh_from_db()
        self.assertEqual(first.review, "Second time is better.")
        self.assertTrue(self.sent(first))

    def test_a_rating_given_with_a_rewatch_leaves_the_first_post_as_it_was_sent(self):
        first = self.log()

        self.log(day=timezone.now(), rating=4.5)

        first.refresh_from_db()
        self.assertEqual(first.rating, 4.5)
        self.assertFalse(self.sent(first))

    def test_a_rewatch_says_it_is_one(self):
        self.log()

        rewatch = self.log(day=timezone.now())

        self.assertTrue(
            rewatch.activity.payload["object"]["content"].startswith("Rewatched "),
            rewatch.activity.payload["object"]["content"],
        )

    def test_the_first_viewing_says_watched(self):
        first = self.log()

        self.log(day=timezone.now())

        first.refresh_from_db()
        self.assertTrue(first.activity.payload["object"]["content"].startswith("Watched "))


@override_settings(ACTIVITYPUB_ENABLED=True, ACTIVITYPUB_DOMAIN="https://example.com")
class LeavingTheShelfTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        cls.movie = complete_movie()
        cls.movie.refresh_from_db()
        cls.user = User.objects.create_user("viewer", password="pass-for-tests")

    def viewing(self, day):
        entry = log_viewing(
            self.user,
            Watched(user=self.user, movie=self.movie),
            watched_date=day,
            watched_precision=Precision.DAY,
            rating=None,
            review="",
            spoiler=False,
            visibility="public",
        )
        self.age(entry)
        return entry

    def age(self, entry):
        old = timezone.now() - CORRECTION_WINDOW - datetime.timedelta(minutes=5)
        Watched.objects.filter(pk=entry.pk).update(created_at=old)
        FediActivity.objects.filter(pk=entry.activity_id).update(created_at=old)
        entry.refresh_from_db()

    def removals(self):
        return FediActivity.objects.filter(type="Remove")

    def test_taking_back_one_of_two_viewings_says_nothing_of_the_shelf(self):
        first = self.viewing(LONG_AGO)
        self.viewing(timezone.now() - datetime.timedelta(days=2))

        remove_viewing(first)

        self.assertFalse(self.removals().exists())

    def test_taking_back_the_last_viewing_says_it_left_the_shelf_once(self):
        first = self.viewing(LONG_AGO)
        second = self.viewing(timezone.now() - datetime.timedelta(days=2))

        remove_viewing(first)
        remove_viewing(Watched.objects.get(pk=second.pk))

        self.assertEqual(self.removals().count(), 1)

    def test_a_viewing_whose_post_is_gone_says_nothing(self):
        entry = self.viewing(LONG_AGO)
        FediActivity.objects.filter(pk=entry.activity_id).update(deleted_at=timezone.now())
        entry.refresh_from_db()

        remove_viewing(entry)

        self.assertFalse(self.removals().exists())

    def test_leaving_the_shelf_is_said_to_the_readers_of_the_post(self):
        entry = self.viewing(LONG_AGO)
        FediActivity.objects.filter(pk=entry.activity_id).update(visibility="followers")
        entry.refresh_from_db()

        remove_viewing(entry)

        removal = self.removals().get()
        self.assertEqual(removal.visibility, "followers")
        self.assertNotIn("https://www.w3.org/ns/activitystreams#Public", removal.payload["to"])

    def test_the_shelf_is_left_where_the_widest_post_was_read(self):
        older = self.viewing(LONG_AGO)
        FediActivity.objects.filter(pk=older.activity_id).update(visibility="direct")
        self.viewing(timezone.now() - datetime.timedelta(days=2))

        for entry in Watched.objects.filter(user=self.user, movie=self.movie):
            remove_viewing(entry)

        removal = self.removals().get()
        self.assertEqual(removal.visibility, "public")

    def test_the_last_viewing_destroyed_still_tells_of_an_older_post_standing(self):
        older = self.viewing(LONG_AGO)
        newer = log_viewing(
            self.user,
            Watched(user=self.user, movie=self.movie),
            watched_date=timezone.now(),
            watched_precision=Precision.DAY,
            rating=None,
            review="",
            spoiler=False,
            visibility="public",
        )
        remove_viewing(older)
        self.assertFalse(self.removals().exists())

        remove_viewing(newer)

        self.assertEqual(self.removals().count(), 1)

    def test_a_viewing_taken_back_before_says_nothing_more_when_destroyed(self):
        first = self.viewing(LONG_AGO)
        second = self.viewing(timezone.now() - datetime.timedelta(days=2))
        remove_viewing(first)
        remove_viewing(Watched.objects.get(pk=second.pk))
        self.assertEqual(self.removals().count(), 1)

        remove_viewing(Watched.all_viewings.get(pk=first.pk), forget=True)

        self.assertEqual(self.removals().count(), 1)


@override_settings(ACTIVITYPUB_ENABLED=True, ACTIVITYPUB_DOMAIN="https://example.com")
class WatchlistTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        cls.movie = complete_movie()
        cls.movie.refresh_from_db()
        cls.user = User.objects.create_user("viewer", password="pass-for-tests")

    def test_putting_a_film_back_on_the_list_minutes_later_publishes_it_again(self):
        shelve_movie(self.user, self.movie)
        unshelve_movie(self.user, self.movie)

        again = shelve_movie(self.user, self.movie)

        self.assertTrue(again.ap_object_id)
        self.assertEqual(FediActivity.objects.filter(type="Create").count(), 1)
        self.assertEqual(FediActivity.objects.filter(type="Delete").count(), 1)


@override_settings(ACTIVITYPUB_ENABLED=True, ACTIVITYPUB_DOMAIN="https://example.com")
class AnotherAudienceTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        cls.movie = complete_movie()
        cls.movie.refresh_from_db()
        cls.user = User.objects.create_user("viewer", password="pass-for-tests")

    def setUp(self):
        self.client.force_login(self.user)
        self.entry = log_viewing(
            self.user,
            Watched(user=self.user, movie=self.movie),
            watched_date=timezone.now(),
            watched_precision=Precision.DAY,
            rating=None,
            review="",
            spoiler=False,
            visibility="public",
        )

    def edit(self, visibility):
        return self.client.post(
            reverse("edit_watched", args=[self.entry.id]),
            {
                "watched_date": timezone.localdate().isoformat(),
                "rating": "",
                "review": "",
                "visibility": visibility,
            },
            follow=True,
        )

    def test_the_member_is_told_the_old_post_s_replies_are_gone(self):
        response = self.edit("followers")

        self.assertContains(response, "replies and reactions to the old post are gone")

    def test_nothing_is_said_when_the_audience_stays(self):
        response = self.edit("public")

        self.assertNotContains(response, "replies and reactions to the old post are gone")


@override_settings(ACTIVITYPUB_ENABLED=True, ACTIVITYPUB_DOMAIN="https://example.com")
class NothingChangedTests(TestCase):
    """A correction saved exactly as it stood writes and posts nothing, and says so."""

    @classmethod
    def setUpTestData(cls):
        cls.movie = complete_movie()
        cls.movie.refresh_from_db()
        cls.user = User.objects.create_user("viewer", password="pass-for-tests")

    def setUp(self):
        self.client.force_login(self.user)
        self.first = log_viewing(
            self.user,
            Watched(user=self.user, movie=self.movie),
            watched_date=LONG_AGO,
            watched_precision=Precision.DAY,
            rating=4.0,
            review="Holds up.",
            spoiler=False,
            visibility="public",
        )

    def edit(self, entry, **changes):
        sent = {
            "watched_date": timezone.localdate(entry.watched_date).isoformat(),
            "rating": "4.0",
            "review": "Holds up.",
            "visibility": "public",
            **changes,
        }
        return self.client.post(reverse("edit_watched", args=[entry.id]), sent, follow=True)

    def test_a_correction_saved_as_it_stood_says_nothing_changed(self):
        notes = FediActivity.objects.count()

        response = self.edit(self.first)

        self.assertContains(response, "Nothing changed.")
        self.assertNotContains(response, "Your log has been saved.")
        self.assertEqual(FediActivity.objects.count(), notes)

    def test_a_rewatch_saved_with_the_grade_it_shows_says_nothing_changed(self):
        rewatch = log_viewing(
            self.user,
            Watched(user=self.user, movie=self.movie),
            watched_date=timezone.now(),
            watched_precision=Precision.DAY,
            rating=4.0,
            review="Holds up.",
            spoiler=False,
            visibility="public",
        )
        notes = FediActivity.objects.count()

        response = self.edit(rewatch)

        self.assertContains(response, "Nothing changed.")
        self.assertEqual(FediActivity.objects.count(), notes)

    def test_a_correction_that_changes_something_is_saved(self):
        response = self.edit(self.first, rating="3.5")

        self.assertContains(response, "Your log has been saved.")
        self.first.refresh_from_db()
        self.assertEqual(self.first.rating, 3.5)


@override_settings(ACTIVITYPUB_ENABLED=True, ACTIVITYPUB_DOMAIN="https://example.com")
class OneRemovalRuleTests(TestCase):
    """A press on an old post is asked about by the server, wherever the press came from."""

    @classmethod
    def setUpTestData(cls):
        cls.movie = complete_movie()
        cls.movie.refresh_from_db()
        cls.user = User.objects.create_user("viewer", password="pass-for-tests")

    def setUp(self):
        self.client.force_login(self.user)
        self.entry = log_viewing(
            self.user,
            Watched(user=self.user, movie=self.movie),
            watched_date=LONG_AGO,
            watched_precision=Precision.DAY,
            rating=None,
            review="",
            spoiler=False,
            visibility="public",
        )
        old = timezone.now() - CORRECTION_WINDOW - datetime.timedelta(minutes=5)
        Watched.objects.filter(pk=self.entry.pk).update(created_at=old)
        FediActivity.objects.filter(pk=self.entry.activity_id).update(created_at=old)
        self.page = reverse("retract_watched", args=[self.entry.id])

    def test_a_press_on_an_old_post_is_sent_to_the_page_and_does_nothing(self):
        response = self.client.post(reverse("remove_watched", args=[self.entry.id]))

        self.assertRedirects(response, self.page, status_code=303, target_status_code=200)
        self.assertTrue(Watched.objects.filter(pk=self.entry.pk).exists())

    def test_a_script_pressing_it_is_told_to_open_the_page(self):
        response = self.client.post(
            reverse("remove_watched", args=[self.entry.id]), headers={"HX-Request": "true"}
        )

        self.assertEqual(response["HX-Redirect"], self.page)

    def test_an_old_viewing_that_never_had_a_post_is_deleted_in_one_press(self):
        Watched.objects.filter(pk=self.entry.pk).update(ap_object_id="", activity=None)

        self.client.post(reverse("remove_watched", args=[self.entry.id]))

        self.assertFalse(Watched.all_viewings.filter(pk=self.entry.pk).exists())
        self.assertTrue(WatchedRemoval.objects.filter(user=self.user, movie=self.movie).exists())

    def test_the_page_answers_with_the_post_deleted(self):
        self.client.post(self.page, {"forget": "1"})

        self.assertFalse(Watched.all_viewings.filter(pk=self.entry.pk).exists())

    def test_an_answer_sent_twice_lands_back_on_the_film(self):
        self.client.post(self.page, {"keep": "1"})

        again = self.client.post(self.page, {"keep": "1"})

        self.assertRedirects(
            again, reverse("movie_details", args=[self.movie.id]), fetch_redirect_response=False
        )

    def test_the_page_is_short(self):
        response = self.client.get(self.page)

        self.assertContains(response, "Posted on")
        self.assertNotContains(response, "Either way this comes off your shelf")

    def test_an_old_watchlist_line_is_asked_about_too(self):
        line = shelve_movie(self.user, self.movie)
        FediActivity.objects.filter(object_id=line.ap_object_id).update(
            created_at=timezone.now() - datetime.timedelta(days=1)
        )
        type(line).objects.filter(pk=line.pk).update(
            added_date=timezone.now() - datetime.timedelta(days=1)
        )

        response = self.client.post(reverse("remove_watchlist", args=[self.movie.id]))

        page = reverse("retract_watchlist", args=[self.movie.id])
        self.assertRedirects(response, page, status_code=303, target_status_code=200)


@override_settings(ACTIVITYPUB_ENABLED=True, ACTIVITYPUB_DOMAIN="https://example.com")
class WatchedAgainTests(TestCase):
    """A rewatch from the site: today in one press, or another day from its form."""

    @classmethod
    def setUpTestData(cls):
        cls.movie = complete_movie()
        cls.movie.refresh_from_db()
        cls.user = User.objects.create_user("viewer", password="pass-for-tests")

    def setUp(self):
        self.client.force_login(self.user)

    def first(self, day=LONG_AGO, precision=Precision.DAY, rating=4.0):
        return log_viewing(
            self.user,
            Watched(user=self.user, movie=self.movie),
            watched_date=day,
            watched_precision=precision,
            rating=rating,
            review="",
            spoiler=False,
            visibility="public",
        )

    def again(self, day):
        return self.client.post(
            reverse("watch_again", args=[self.movie.id]),
            {"watched_date": day.isoformat(), "date_order": "ymd", "visibility": "public"},
            follow=True,
        )

    def latest(self):
        return Watched.objects.filter(user=self.user, movie=self.movie).order_by("-pk").first()

    def test_watched_again_today_is_a_rewatch_sent_and_ungraded(self):
        first = self.first()

        self.client.post(reverse("add_watched", args=[self.movie.id]))

        rewatch = self.latest()
        self.assertNotEqual(rewatch.pk, first.pk)
        self.assertIsNone(rewatch.rating)
        self.assertFalse(rewatch.activity.backfilled)
        self.assertTrue(rewatch.activity.payload["object"]["content"].startswith("Rewatched "))
        first.refresh_from_db()
        self.assertEqual(first.rating, 4.0)

    def test_watched_again_today_twice_writes_nothing_more(self):
        self.first()
        self.client.post(reverse("add_watched", args=[self.movie.id]))
        notes = FediActivity.objects.count()

        response = self.client.post(reverse("add_watched", args=[self.movie.id]), follow=True)

        self.assertEqual(Watched.objects.filter(user=self.user).count(), 2)
        self.assertEqual(FediActivity.objects.count(), notes)
        self.assertContains(response, "Nothing changed.")

    def test_a_rewatch_on_another_day_is_sent_or_published_by_its_date(self):
        self.first()

        self.again(timezone.localdate() - datetime.timedelta(days=3))
        recent = self.latest()
        self.again(datetime.date(2015, 6, 1))
        old = self.latest()

        self.assertFalse(recent.activity.backfilled)
        self.assertTrue(old.activity.backfilled)
        self.assertIsNone(old.rating)

    def test_a_rewatch_before_the_first_viewing_is_refused_under_the_date(self):
        self.first()

        response = self.again(datetime.date(2001, 1, 1))

        self.assertContains(response, "Your first viewing is dated")
        self.assertEqual(Watched.objects.filter(user=self.user).count(), 1)

    def test_a_rewatch_dated_to_the_year_of_the_first_is_not_before_it(self):
        self.first(day=timezone.make_aware(datetime.datetime(2020, 6, 15)))

        self.client.post(
            reverse("watch_again", args=[self.movie.id]),
            {"watched_date": "2020", "date_order": "ymd", "visibility": "public"},
        )

        self.assertEqual(Watched.objects.filter(user=self.user).count(), 2)

    def test_a_rewatch_corrected_to_before_the_first_is_refused(self):
        self.first()
        self.again(timezone.localdate() - datetime.timedelta(days=3))
        rewatch = self.latest()

        response = self.client.post(
            reverse("edit_watched", args=[rewatch.id]),
            {"watched_date": "2001-01-01", "date_order": "ymd", "visibility": "public"},
        )

        self.assertContains(response, "Your first viewing is dated")
        rewatch.refresh_from_db()
        self.assertEqual(
            timezone.localdate(rewatch.watched_date),
            timezone.localdate() - datetime.timedelta(days=3),
        )

    def test_a_day_given_to_an_undated_viewing_dates_it_and_sends_it_when_recent(self):
        undated = self.first(day=None, precision=Precision.UNKNOWN)
        self.assertTrue(undated.activity.backfilled)

        self.client.post(reverse("add_watched", args=[self.movie.id]))

        self.assertEqual(Watched.objects.filter(user=self.user).count(), 1)
        undated.refresh_from_db()
        self.assertEqual(timezone.localdate(undated.watched_date), timezone.localdate())
        self.assertEqual(undated.rating, 4.0)
        self.assertEqual(undated.activity.type, "Update")
        self.assertFalse(undated.activity.backfilled)

    def test_an_undated_viewing_given_an_old_day_stays_unsent(self):
        undated = self.first(day=None, precision=Precision.UNKNOWN)

        self.again(datetime.date(2015, 6, 1))

        undated.refresh_from_db()
        self.assertEqual(timezone.localdate(undated.watched_date), datetime.date(2015, 6, 1))
        self.assertTrue(undated.activity.backfilled)

    def test_the_menu_of_a_watched_movie_offers_to_log_it_again(self):
        self.first()

        response = self.client.get(reverse("movie_details", args=[self.movie.id]))

        self.assertContains(response, "Watched again today")
        self.assertContains(response, reverse("watch_again", args=[self.movie.id]))
