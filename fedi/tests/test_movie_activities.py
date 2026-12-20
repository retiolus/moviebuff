from datetime import UTC, datetime
from unittest.mock import MagicMock, patch

from django.contrib.auth import get_user_model
from django.test import TestCase, override_settings
from django.utils import timezone

from fedi.audience import AS_PUBLIC
from fedi.models import FediActivity, FediFollower, FediLike, FediRemoteActor
from fedi.services.blocks import record_block
from fedi.utils import ensure_note_collections
from movies.entries import shelve_movie, unshelve_movie
from movies.models import Movie, Watched
from movies.publishing import publish_viewing
from movies.tests.factories import corrected, destroyed, logged
from notifications import services as notify
from notifications.models import Notification
from notifications.selectors import previews_for


# The zone is pinned: the note names the member's day, and midnight UTC is already the day before
# here.
@override_settings(
    ACTIVITYPUB_ENABLED=True,
    ACTIVITYPUB_DOMAIN="https://example.com",
    ROOT_URLCONF="moviebuff.urls",
    TIME_ZONE="Europe/Paris",
)
class MovieActivityTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        User = get_user_model()
        cls.user = User.objects.create_user(username="alice", password="pwd")
        profile = cls.user.userprofile
        profile.fedi_enabled = True
        profile.save()
        cls.movie = Movie.objects.create(
            tmdb_id=1,
            imdb_id="tt123",
            title="The Movie",
            overview="Test",
            release_date="2020-01-01",
            tmdb_poster_path="https://img.example/movie.jpg",
        )

    def test_watchlist_add_creates_activity(self):
        shelve_movie(self.user, self.movie)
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
        entry = shelve_movie(self.user, self.movie)
        entry.refresh_from_db()
        obj = FediActivity.objects.get().payload["object"]
        self.assertEqual(entry.ap_object_id, obj["id"])

    def test_backfill_note_collections(self):
        shelve_movie(self.user, self.movie)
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

    def test_watched_logged_creates_activity(self):
        # Half past midnight here is still the day before in UTC: the note names the member's day.
        logged(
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
        # Takahe/NeoDB answers 500 on an embedded ``actor`` object: send its IRI.
        profile = self.user.userprofile
        profile.avatar_url = "https://example.com/avatar.jpg"
        profile.save()
        shelve_movie(self.user, self.movie)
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
            logged(
                user=self.user,
                movie=self.movie,
                watched_date=timezone.now(),
            )
        self.assertEqual(FediActivity.objects.count(), 1)
        task_mock.delay.assert_called_once()
        task_mock.assert_not_called()

    def test_rating_updated_creates_activity(self):
        watched = logged(
            user=self.user,
            movie=self.movie,
            watched_date=timezone.now(),
        )
        corrected(watched, rating=4.0)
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
        watched = logged(
            user=self.user,
            movie=self.movie,
            watched_date=timezone.now(),
        )
        first_act = FediActivity.objects.get()
        first_id = first_act.ap_id
        corrected(watched, rating=4.0)
        corrected(watched, rating=5.0)
        self.assertEqual(FediActivity.objects.count(), 1)
        act = FediActivity.objects.get()
        self.assertEqual(act.type, "Update")
        # The row keeps the Create's id; the edit goes out under one of its own.
        self.assertEqual(act.ap_id, first_id)
        self.assertNotEqual(act.payload["id"], first_id)
        self.assertIn("5.0", act.payload["object"]["content"])
        self.assertEqual(act.payload["object"]["rating"], 5.0)

    def test_moving_a_viewing_to_another_day_updates_the_note(self):
        # A corrected viewing date must raise an Update, or the note keeps the old day.
        watched = logged(
            user=self.user,
            movie=self.movie,
            watched_date=datetime(2026, 8, 17, 19, 41, tzinfo=UTC),
        )
        corrected(watched, watched_date=datetime(2026, 1, 11, tzinfo=UTC))

        act = FediActivity.objects.get()
        self.assertEqual(act.type, "Update")
        self.assertTrue(act.payload["object"]["startTime"].startswith("2026-01-11"))
        self.assertIn("2026-01-11", act.payload["object"]["content"])

    def test_review_created_creates_activity(self):
        watched = logged(
            user=self.user,
            movie=self.movie,
            watched_date=timezone.now(),
        )
        corrected(watched, review="Great!")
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
        watched = logged(
            user=self.user,
            movie=self.movie,
            watched_date=timezone.now(),
        )
        corrected(watched, review="First!")
        note_id = FediActivity.objects.get().payload["object"]["id"]

        corrected(watched, review="Updated review")

        activity = FediActivity.objects.get()
        obj = activity.payload["object"]
        self.assertEqual(FediActivity.objects.count(), 1)
        self.assertEqual(activity.type, "Update")
        self.assertIsInstance(obj, dict)
        self.assertEqual(obj["id"], note_id)
        self.assertIn("Updated review", obj["content"])
        self.assertEqual(obj["review"], "Updated review")

    def test_timeline_shows_rating_and_review(self):
        watched = logged(
            user=self.user,
            movie=self.movie,
            watched_date=timezone.now(),
        )
        corrected(watched, rating=4.0, review="Great!")
        response = self.client.get(f"/users/{self.user.username}?tab=activity")
        self.assertContains(response, "Rated 4.0 out of 5")
        self.assertContains(response, "Great!")
        self.assertNotContains(response, "#Movie")

    def test_review_delete_marks_activity_deleted(self):
        watched = logged(
            user=self.user,
            movie=self.movie,
            watched_date=timezone.now(),
        )
        corrected(watched, review="Great!")
        act = FediActivity.objects.get()
        destroyed(watched)
        act.refresh_from_db()
        self.assertEqual(act.type, "Delete")
        self.assertIsNotNone(act.deleted_at)

    def test_no_activity_when_disabled(self):
        profile = self.user.userprofile
        profile.fedi_enabled = False
        profile.save()
        shelve_movie(self.user, self.movie)
        self.assertEqual(FediActivity.objects.count(), 1)
        from fedi.models import FediDelivery

        self.assertEqual(FediDelivery.objects.count(), 0)

    @override_settings(ACTIVITYPUB_ENABLED=False)
    def test_global_ap_disabled_records_activity(self):
        shelve_movie(self.user, self.movie)
        self.assertEqual(FediActivity.objects.count(), 1)
        from fedi.models import FediDelivery

        self.assertEqual(FediDelivery.objects.count(), 0)

    def test_activity_has_published_and_updated(self):
        shelve_movie(self.user, self.movie)
        act = FediActivity.objects.order_by("-id").first()
        obj = act.payload["object"]
        self.assertIn("published", act.payload)
        self.assertIn("published", obj)

        watched = logged(
            user=self.user,
            movie=self.movie,
            watched_date=timezone.now(),
        )
        corrected(watched, rating=3.0)
        corrected(watched, rating=4.0)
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
    """A withdrawal is read against ``fedi_enabled`` alone."""

    @classmethod
    def setUpTestData(cls):
        User = get_user_model()
        cls.user = User.objects.create_user(username="alice", password="pwd")
        cls.movie = Movie.objects.create(tmdb_id=1, title="The Movie")

    def shelve(self):
        with self.captureOnCommitCallbacks(execute=True):
            entry = shelve_movie(self.user, self.movie)
        entry.refresh_from_db()
        self.assertTrue(entry.ap_object_id, "the add is expected to have written a note")
        return entry

    @patch("fedi.utils.enqueue_fanout")
    def test_a_member_who_left_the_fediverse_withdraws_nothing(self, fanout):
        self.shelve()
        profile = self.user.userprofile
        profile.fedi_enabled = False
        profile.save()
        fanout.reset_mock()
        with self.captureOnCommitCallbacks(execute=True):
            unshelve_movie(self.user, self.movie, forget=True)
        self.assertEqual(fanout.call_count, 0)


CAROL = "https://films.example/users/carol"
BOB_ID = "https://example.com/users/bob"


@override_settings(
    ACTIVITYPUB_ENABLED=True,
    ACTIVITYPUB_DOMAIN="https://example.com",
    ROOT_URLCONF="moviebuff.urls",
    CELERY_TASK_ALWAYS_EAGER=False,
)
class ReviewMentionTests(TestCase):
    """A review naming accounts reaches them, as a Mastodon post naming them does."""

    @classmethod
    def setUpTestData(cls):
        User = get_user_model()
        cls.user = User.objects.create_user(username="alice", password="pwd")
        cls.bob = User.objects.create_user(username="bob", password="pwd")
        FediRemoteActor.objects.create(id=CAROL, username="carol", host="films.example")
        cls.movie = Movie.objects.create(tmdb_id=1, title="The Movie", overview="Test")

    def sends(self, write):
        with (
            patch("fedi.tasks.send_to_actor.delay") as sent,
            self.captureOnCommitCallbacks(execute=True),
        ):
            entry = write()
        return entry, [(call.args[1], call.args[2]["type"]) for call in sent.call_args_list]

    def test_a_review_names_addresses_and_tells_the_accounts_it_mentions(self):
        cases = (
            ("public", [AS_PUBLIC], [self.user.fediactor.followers_url, BOB_ID, CAROL], True),
            ("followers", [self.user.fediactor.followers_url], [BOB_ID, CAROL], True),
            ("direct", [], [], False),
        )
        for visibility, to, cc, reaches in cases:
            with self.subTest(visibility=visibility):
                Notification.objects.all().delete()
                entry, sent = self.sends(
                    lambda visibility=visibility: logged(
                        user=self.user,
                        movie=self.movie,
                        watched_date=timezone.now(),
                        visibility=visibility,
                        review="Ask @bob and @carol@films.example",
                    )
                )
                obj = entry.activity.payload["object"]

                self.assertEqual((obj["to"], obj["cc"]), (to, cc))
                self.assertEqual(sent, [(CAROL, "Create")] if reaches else [])
                told = Notification.objects.filter(recipient=self.bob, kind=Notification.MENTION)
                self.assertEqual(told.count(), int(reaches))
                # Named, he reads it, followers' or not: his line shows the film.
                previews = previews_for(told, self.bob)
                self.assertEqual(
                    [line["title"] for line in previews.values()], ["The Movie"] * reaches
                )
                mentioned = [tag["href"] for tag in obj["tag"] if tag["type"] == "Mention"]
                self.assertEqual(mentioned, [BOB_ID, CAROL] if reaches else [])

    def test_a_spoiler_tells_the_named_its_warning_and_not_its_words(self):
        logged(
            user=self.user,
            movie=self.movie,
            watched_date=timezone.now(),
            review="@bob the twist is that he was dead",
            spoiler=True,
        )

        said = Notification.objects.get(recipient=self.bob, kind=Notification.MENTION)
        self.assertNotIn("twist", said.subject_text)
        self.assertIn("The Movie", said.subject_text)

    def test_imported_words_name_nobody(self):
        entry = Watched.objects.create(
            user=self.user, movie=self.movie, review="Thanks @bob", watched_date=timezone.now()
        )
        publish_viewing(entry, sent=False, quiet=True)
        entry.refresh_from_db()

        self.assertNotIn("Mention", str(entry.activity.payload["object"]["tag"]))
        self.assertFalse(Notification.objects.filter(recipient=self.bob).exists())

    def test_words_that_stay_here_name_nobody(self):
        self.user.userprofile.fedi_enabled = False
        self.user.userprofile.save(update_fields=["fedi_enabled"])
        entry = logged(
            user=self.user, movie=self.movie, watched_date=timezone.now(), review="Thanks @bob"
        )

        self.assertNotIn("Mention", str(entry.activity.payload["object"]["tag"]))

    def test_an_edit_reaches_whoever_it_names_now_or_named_before(self):
        entry, _ = self.sends(
            lambda: logged(
                user=self.user, movie=self.movie, watched_date=timezone.now(), review="Ask @bob"
            )
        )
        told = Notification.objects.filter(recipient=self.bob, kind=Notification.MENTION)

        corrected(entry, review="Ask @bob, again")
        # His line says the words as they stand, and a member it stops naming loses it.
        self.assertEqual(list(told.values_list("subject_text", flat=True)), ["Ask @bob, again"])
        # An edit claimed by another account rewrites nothing.
        forged = {"id": entry.ap_object_id, "review": "Forged"}
        notify.mentioned(self.bob, {"actor_id": "https://evil.example/users/eve"}, forged)
        self.assertEqual(list(told.values_list("subject_text", flat=True)), ["Ask @bob, again"])
        _, sent = self.sends(lambda: corrected(entry, review="Ask @carol@films.example"))
        self.assertEqual(sent, [(CAROL, "Create"), (CAROL, "Update")])
        self.assertFalse(told.exists())

        _, sent = self.sends(lambda: corrected(entry, review="Never mind"))
        self.assertEqual(sent, [(CAROL, "Update")])

        # Named, then blocking: the next edit is not hers to read.
        self.sends(lambda: corrected(entry, review="Ask @carol@films.example"))
        record_block(self.user.fediactor, CAROL)
        _, sent = self.sends(lambda: corrected(entry, review="Never mind, again"))
        self.assertEqual(sent, [])

    def test_an_entry_rewritten_in_one_gesture_tells_whoever_it_names_once_as_it_ends(self):
        entry, _ = self.sends(
            lambda: logged(
                user=self.user,
                movie=self.movie,
                watched_date=timezone.now(),
                review="Ask @carol@films.example",
            )
        )

        def gesture():
            corrected(entry, review="Ask @carol@films.example, again")
            corrected(entry, review="Ask @carol@films.example, at last")

        with (
            patch("fedi.tasks.send_to_actor.delay") as sent,
            self.captureOnCommitCallbacks(execute=True),
        ):
            gesture()

        [(_, target, payload)] = [call.args for call in sent.call_args_list]
        self.assertEqual((target, payload["type"]), (CAROL, "Update"))
        self.assertIn("at last", payload["object"]["content"])

    def test_a_withdrawn_review_is_withdrawn_from_whoever_it_named_once_each(self):
        # A follower stored as NeoDB spells it, named too: the fanout reaches him.
        dan = "https://films.example/users/dan"
        FediRemoteActor.objects.create(id=dan, username="dan", host="films.example")
        FediFollower.objects.create(
            actor=self.user.fediactor, remote_actor_id=f"{dan}/", state=FediFollower.ACCEPTED
        )
        entry, sent = self.sends(
            lambda: logged(
                user=self.user,
                movie=self.movie,
                watched_date=timezone.now(),
                review="Ask @carol@films.example and @dan@films.example",
            )
        )
        self.assertEqual(sent, [(CAROL, "Create")])
        # Rewritten quietly in between, as a merge or an episode's tick does: it still names her.
        publish_viewing(entry, sent=True, quiet=True)
        # She liked it as well: one Delete, not one per reason.
        FediLike.objects.create(
            parent_note_id=entry.ap_object_id, ap_id=f"{CAROL}/likes/1", actor_id=f"{CAROL}/"
        )

        _, sent = self.sends(lambda: destroyed(entry))

        self.assertEqual(sent, [(CAROL, "Delete")])
