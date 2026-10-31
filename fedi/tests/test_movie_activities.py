from datetime import UTC, datetime
from unittest.mock import MagicMock, patch

from django.contrib.auth import get_user_model
from django.core.cache import cache
from django.test import TestCase, override_settings
from django.utils import timezone

from fedi.models import FediActivity, FediFollower
from fedi.utils import ensure_note_collections
from movies.models import Movie, Watched, Watchlist


# The zone is pinned because these assertions name a day. A note says the day the
# member watched, so the instants below are read where this server thinks it is —
# and midnight UTC is already the day before seven hours west of here.
@override_settings(
    ACTIVITYPUB_ENABLED=True,
    ACTIVITYPUB_DOMAIN="https://example.com",
    ROOT_URLCONF="moviebuff.urls",
    TIME_ZONE="Europe/Paris",
)
class MovieActivityTests(TestCase):
    def setUp(self):
        cache.clear()
        User = get_user_model()
        self.user = User.objects.create_user(username="alice", password="pwd")
        profile = self.user.userprofile
        profile.fedi_enabled = True
        profile.save()
        self.movie = Movie.objects.create(
            tmdb_id=1,
            imdb_id="tt123",
            title="The Movie",
            overview="Test",
            release_date="2020-01-01",
            tmdb_poster_path="https://img.example/movie.jpg",
        )

    def test_watchlist_add_creates_activity(self):
        Watchlist.objects.create(user=self.user, movie=self.movie)
        activity = FediActivity.objects.order_by("-id").first()
        obj = activity.payload["object"]
        self.assertIn("Added", obj["content"])
        self.assertIn(
            f'href="https://example.com/movies/details/{self.movie.id}/"',
            obj["content"],
        )
        attachment = obj["attachment"][0]
        self.assertEqual(attachment["url"], self.movie.poster_url_card)
        self.assertEqual(attachment["name"], f"Poster: {self.movie.title}")
        self.assertEqual(attachment["type"], "Document")
        self.assertTrue(attachment["mediaType"].startswith("image/"))
        self.assertEqual(obj["url"], obj["id"])
        self.assertEqual(obj["attributedTo"], self.user.fediactor.actor_id)
        self.assertEqual(activity.payload["to"], ["https://www.w3.org/ns/activitystreams#Public"])
        self.assertEqual(activity.payload["cc"], [self.user.fediactor.followers_url])
        self.assertEqual(obj["to"], ["https://www.w3.org/ns/activitystreams#Public"])
        self.assertEqual(obj["cc"], [self.user.fediactor.followers_url])
        self.assertEqual(obj["likes"]["id"], f"{obj['id']}/likes")
        self.assertEqual(obj["likes"]["type"], "Collection")
        self.assertEqual(obj["shares"]["id"], f"{obj['id']}/shares")
        self.assertEqual(obj["shares"]["type"], "Collection")
        self.assertIn("movie", obj)
        self.assertEqual(obj["movie"]["tmdb_id"], self.movie.tmdb_id)
        self.assertEqual(obj["movie"]["imdb_id"], self.movie.imdb_id)

    def test_a_watchlist_row_remembers_the_note_it_was_published_as(self):
        # Without it, the member's own history has an action it cannot open.
        entry = Watchlist.objects.create(user=self.user, movie=self.movie)
        entry.refresh_from_db()
        obj = FediActivity.objects.get().payload["object"]
        self.assertEqual(entry.ap_object_id, obj["id"])

    def test_a_watchlist_row_nothing_was_published_for_points_nowhere(self):
        Watchlist.objects.create(user=self.user, movie=self.movie)
        Watchlist.objects.filter(user=self.user, movie=self.movie).delete()

        again = Watchlist.objects.create(user=self.user, movie=self.movie)

        self.assertEqual(FediActivity.objects.count(), 1)
        self.assertEqual(again.ap_object_id, "")

    def test_backfill_note_collections(self):
        Watchlist.objects.create(user=self.user, movie=self.movie)
        activity = FediActivity.objects.get()
        obj = activity.payload["object"]
        del obj["likes"]
        del obj["shares"]
        activity.payload["object"] = obj
        activity.save(update_fields=["payload"])
        ensure_note_collections(activity)
        activity.refresh_from_db()
        obj = activity.payload["object"]
        self.assertEqual(obj["likes"]["id"], f"{obj['id']}/likes")
        self.assertEqual(obj["shares"]["id"], f"{obj['id']}/shares")

    def test_watchlist_toggle_coalesces_activity(self):
        Watchlist.objects.create(user=self.user, movie=self.movie)
        Watchlist.objects.filter(user=self.user, movie=self.movie).delete()
        Watchlist.objects.create(user=self.user, movie=self.movie)
        self.assertEqual(FediActivity.objects.count(), 1)

    def test_watched_logged_creates_activity(self):
        # Half past midnight here is still the day before in UTC: the note
        # names the member's day, not the instant's UTC date.
        Watched.objects.create(
            user=self.user,
            movie=self.movie,
            watched_date=datetime(2026, 10, 3, 22, 30, tzinfo=UTC),
        )
        activity = FediActivity.objects.order_by("-id").first()
        obj = activity.payload["object"]
        self.assertIn("Watched", obj["content"])
        self.assertIn("on 2026-10-04.", obj["content"])
        attachment = obj["attachment"][0]
        self.assertEqual(attachment["url"], self.movie.poster_url_card)
        self.assertEqual(attachment["type"], "Document")
        self.assertTrue(attachment["mediaType"].startswith("image/"))
        self.assertIn("#Movie", obj["content"])
        self.assertIn("#Watched", obj["content"])
        self.assertIn("movie", obj)
        self.assertEqual(obj["movie"]["tmdb_id"], self.movie.tmdb_id)
        self.assertEqual(obj["movie"]["imdb_id"], self.movie.imdb_id)

    def test_activity_actor_is_bare_iri(self):
        # An activity references its actor by IRI, not by an embedded object:
        # Takahe/NeoDB answers 500 on a dict in the ``actor`` field. The avatar
        # belongs on the actor document, not repeated inside every activity.
        profile = self.user.userprofile
        profile.avatar_url = "https://example.com/avatar.jpg"
        profile.save()
        Watchlist.objects.create(user=self.user, movie=self.movie)
        activity = FediActivity.objects.order_by("-id").first()
        self.assertEqual(activity.payload["actor"], self.user.fediactor.actor_id)

    @patch("fedi.tasks.deliver_activity")
    def test_watched_logged_delivers_to_followers(self, task_mock):
        task_mock.delay = MagicMock()
        FediFollower.objects.create(
            actor=self.user.fediactor,
            remote_actor_id="https://remote.example/actor",
            inbox="https://remote.example/inbox",
            shared_inbox="",
            state=FediFollower.ACCEPTED,
        )
        with patch("django.db.transaction.on_commit") as on_commit_mock:
            on_commit_mock.side_effect = lambda func, using=None: func()
            Watched.objects.create(
                user=self.user,
                movie=self.movie,
                watched_date=timezone.now(),
            )
        self.assertEqual(FediActivity.objects.count(), 1)
        task_mock.delay.assert_called_once()
        task_mock.assert_not_called()

    def test_rating_updated_creates_activity(self):
        watched = Watched.objects.create(
            user=self.user,
            movie=self.movie,
            watched_date=timezone.now(),
        )
        watched.rating = 4.0
        watched.save()
        activity = FediActivity.objects.get()
        obj = activity.payload["object"]
        self.assertIn("Rated", obj["content"])
        self.assertIn("4.0", obj["content"])
        self.assertIn("⭐️⭐️⭐️⭐️", obj["content"])
        self.assertEqual(obj["rating"], 4.0)
        attachment = obj["attachment"][0]
        self.assertEqual(attachment["url"], self.movie.poster_url_card)
        self.assertEqual(attachment["type"], "Document")
        self.assertTrue(attachment["mediaType"].startswith("image/"))
        self.assertIn("#Rated", obj["content"])
        self.assertIn("movie", obj)
        self.assertEqual(obj["movie"]["tmdb_id"], self.movie.tmdb_id)
        self.assertEqual(obj["movie"]["imdb_id"], self.movie.imdb_id)

    def test_rating_update_updates_existing_activity(self):
        watched = Watched.objects.create(
            user=self.user,
            movie=self.movie,
            watched_date=timezone.now(),
        )
        first_act = FediActivity.objects.get()
        first_id = first_act.ap_id
        watched.rating = 4.0
        watched.save()
        watched.rating = 5.0
        watched.save()
        self.assertEqual(FediActivity.objects.count(), 1)
        act = FediActivity.objects.get()
        self.assertEqual(act.type, "Update")
        self.assertNotEqual(act.ap_id, first_id)
        self.assertIn("5.0", act.payload["object"]["content"])
        self.assertEqual(act.payload["object"]["rating"], 5.0)

    def test_moving_a_viewing_to_another_day_updates_the_note(self):
        # The bug this guards: a viewing whose date was corrected raised no
        # Update, so the note went on naming the day the log was first written —
        # in its sentence and in its startTime — wherever it had reached.
        watched = Watched.objects.create(
            user=self.user,
            movie=self.movie,
            watched_date=datetime(2026, 8, 17, 19, 41, tzinfo=UTC),
        )
        watched.watched_date = datetime(2026, 1, 11, tzinfo=UTC)
        watched.save()

        act = FediActivity.objects.get()
        self.assertEqual(act.type, "Update")
        self.assertTrue(act.payload["object"]["startTime"].startswith("2026-01-11"))
        self.assertIn("2026-01-11", act.payload["object"]["content"])

    def test_review_created_creates_activity(self):
        watched = Watched.objects.create(
            user=self.user,
            movie=self.movie,
            watched_date=timezone.now(),
        )
        watched.review = "Great!"
        watched.save()
        activity = FediActivity.objects.get()
        obj = activity.payload["object"]
        self.assertIn("Great!", obj["content"])
        self.assertNotIn("Read on MovieBuff", obj["content"])
        self.assertIn("#Movie", obj["content"])
        self.assertIn("#Watched", obj["content"])
        self.assertEqual(obj["review"], "Great!")
        self.assertEqual(obj["url"], obj["id"])
        self.assertEqual(obj["attributedTo"], self.user.fediactor.actor_id)
        attachment = obj["attachment"][0]
        self.assertEqual(attachment["url"], self.movie.poster_url_card)
        self.assertEqual(attachment["type"], "Document")
        self.assertTrue(attachment["mediaType"].startswith("image/"))
        self.assertIn("movie", obj)
        self.assertEqual(obj["movie"]["tmdb_id"], self.movie.tmdb_id)
        self.assertEqual(obj["movie"]["imdb_id"], self.movie.imdb_id)

    def test_review_update_has_full_object(self):
        watched = Watched.objects.create(
            user=self.user,
            movie=self.movie,
            watched_date=timezone.now(),
        )
        watched.review = "First!"
        watched.save()
        note_id = FediActivity.objects.get().payload["object"]["id"]

        watched.review = "Updated review"
        watched.save()

        activity = FediActivity.objects.get()
        obj = activity.payload["object"]
        self.assertEqual(FediActivity.objects.count(), 1)
        self.assertEqual(activity.type, "Update")
        self.assertIsInstance(obj, dict)
        self.assertEqual(obj["id"], note_id)
        self.assertIn("Updated review", obj["content"])
        self.assertEqual(obj["review"], "Updated review")

    def test_timeline_shows_rating_and_review(self):
        watched = Watched.objects.create(
            user=self.user,
            movie=self.movie,
            watched_date=timezone.now(),
        )
        watched.rating = 4.0
        watched.review = "Great!"
        watched.save()
        response = self.client.get(f"/users/{self.user.username}?tab=activity")
        # The grade is drawn as stars; this is what it says out loud.
        self.assertContains(response, "Rated 4.0 out of 5")
        self.assertContains(response, "Great!")
        # The sentence written for the Fediverse is not shown twice over.
        self.assertNotContains(response, "#Movie")

    def test_review_delete_marks_activity_deleted(self):
        watched = Watched.objects.create(
            user=self.user,
            movie=self.movie,
            watched_date=timezone.now(),
        )
        watched.review = "Great!"
        watched.save()
        act = FediActivity.objects.get()
        watched.delete()
        act.refresh_from_db()
        self.assertEqual(act.type, "Delete")
        self.assertIsNotNone(act.deleted_at)

    def test_no_activity_when_disabled(self):
        profile = self.user.userprofile
        profile.fedi_enabled = False
        profile.save()
        Watchlist.objects.create(user=self.user, movie=self.movie)
        # Activity is still recorded locally
        self.assertEqual(FediActivity.objects.count(), 1)
        # But no deliveries are enqueued
        from fedi.models import FediDelivery

        self.assertEqual(FediDelivery.objects.count(), 0)

    @override_settings(ACTIVITYPUB_ENABLED=False)
    def test_global_ap_disabled_records_activity(self):
        Watchlist.objects.create(user=self.user, movie=self.movie)
        self.assertEqual(FediActivity.objects.count(), 1)
        from fedi.models import FediDelivery

        self.assertEqual(FediDelivery.objects.count(), 0)

    def test_rating_review_disabled_local_only(self):
        profile = self.user.userprofile
        profile.fedi_rating_review = False
        profile.save()
        watched = Watched.objects.create(
            user=self.user,
            movie=self.movie,
            watched_date=timezone.now(),
        )
        watched.rating = 4.0
        watched.save()
        self.assertEqual(FediActivity.objects.count(), 1)
        from fedi.models import FediDelivery

        self.assertEqual(FediDelivery.objects.count(), 0)

    def test_activity_has_published_and_updated(self):
        Watchlist.objects.create(user=self.user, movie=self.movie)
        act = FediActivity.objects.order_by("-id").first()
        obj = act.payload["object"]
        self.assertIn("published", act.payload)
        self.assertIn("published", obj)

        watched = Watched.objects.create(
            user=self.user,
            movie=self.movie,
            watched_date=timezone.now(),
        )
        watched.rating = 3.0
        watched.save()
        watched.rating = 4.0
        watched.save()
        act = FediActivity.objects.order_by("-id").first()
        obj = act.payload["object"]
        self.assertEqual(act.type, "Update")
        self.assertIn("updated", act.payload)
        self.assertIn("updated", obj)


@override_settings(
    ACTIVITYPUB_ENABLED=True,
    ACTIVITYPUB_DOMAIN="https://example.com",
    ROOT_URLCONF="moviebuff.urls",
)
class DeleteIsNotAPublicationTests(TestCase):
    """Which switch decides that a note already published may be withdrawn.

    Not the one it went out under. Those three say what a member wants published;
    a Delete withdraws a publication, and reading it against them stranded the
    post — a member who kept ``fedi_watchlist`` on and turned ``fedi_rating_review``
    off announced every film they shelved and could never unannounce one.
    """

    def setUp(self):
        cache.clear()
        User = get_user_model()
        self.user = User.objects.create_user(username="alice", password="pwd")
        self.movie = Movie.objects.create(tmdb_id=1, title="The Movie")

    def shelve(self):
        entry = Watchlist.objects.create(user=self.user, movie=self.movie)
        entry.refresh_from_db()
        self.assertTrue(entry.ap_object_id, "the add is expected to have written a note")
        return entry

    @patch("movies.signals.enqueue_fanout")
    def test_a_shelved_film_can_be_unshelved_whatever_the_review_switch_says(self, fanout):
        profile = self.user.userprofile
        profile.fedi_watchlist = True
        profile.fedi_rating_review = False
        profile.save()
        entry = self.shelve()
        self.assertEqual(fanout.call_count, 1, "the add went out to the peers")
        fanout.reset_mock()
        # The withdrawal is fanned out on commit, which a TestCase never reaches
        # on its own — so the callbacks are run here rather than counted at zero
        # and mistaken for a note that was never withdrawn.
        with (
            patch("fedi.services.notes.enqueue_fanout") as withdrawn,
            self.captureOnCommitCallbacks(execute=True),
        ):
            entry.delete()
        self.assertEqual(withdrawn.call_count, 1, "so the withdrawal has to go out too")
        self.assertEqual(FediActivity.objects.get().type, "Delete")

    @patch("movies.signals.enqueue_fanout")
    def test_a_viewing_survives_the_switch_being_turned_off_after_it_went_out(self, fanout):
        """The same failure reached the other shelf by a slower road.

        A viewing is published under ``fedi_rating_review``, so the two agreed for
        as long as nobody touched the switch. Turning it off afterwards is the
        ordinary thing a member does when they want to stop broadcasting — and it
        used to take with it their only way of withdrawing what they had already
        broadcast.
        """
        entry = Watched.objects.create(
            user=self.user, movie=self.movie, watched_date=timezone.now(), rating=4.0
        )
        entry.refresh_from_db()
        self.assertTrue(entry.ap_object_id, "the viewing is expected to have gone out")

        profile = self.user.userprofile
        profile.fedi_rating_review = False
        profile.save()

        with (
            patch("fedi.services.notes.enqueue_fanout") as withdrawn,
            self.captureOnCommitCallbacks(execute=True),
        ):
            entry.delete()
        self.assertEqual(withdrawn.call_count, 1)
        self.assertEqual(FediActivity.objects.get().type, "Delete")

    @patch("fedi.services.notes.enqueue_fanout")
    def test_a_member_who_left_the_fediverse_withdraws_nothing(self, fanout):
        # The master switch is the one condition that still holds: a member who
        # has stopped federating is not made to send anything on their way out.
        entry = self.shelve()
        profile = self.user.userprofile
        profile.fedi_enabled = False
        profile.save()
        fanout.reset_mock()
        with self.captureOnCommitCallbacks(execute=True):
            entry.delete()
        self.assertEqual(fanout.call_count, 0)
