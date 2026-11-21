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
from django.utils import timezone

from fedi.models import FediActivity
from moviebuff.shelf_rows import CORRECTION_WINDOW
from moviebuff.viewing_dates import Precision
from movies.entries import log_viewing, remove_viewing, shelve_movie, unshelve_movie
from movies.models import Watched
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
