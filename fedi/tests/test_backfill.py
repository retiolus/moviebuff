"""Writing a member's past without announcing it.

A note made by an import has to be a real note — a peer reading the account
tomorrow finds the history there — and must reach nobody's feed today. Both
halves are tested, because getting either one wrong is invisible until it is a
thousand deliveries or a missing decade.
"""

from django.contrib.auth import get_user_model
from django.test import TestCase
from django.urls import reverse
from django.utils import timezone

from fedi.backfill import backfilling, is_backfilling
from fedi.models import FediActivity, FediDelivery, FediFollower
from movies.models import Movie, Watched


def a_note(actor, *, note_id="https://example.test/notes/1"):
    return {
        "id": "https://example.test/activities/1",
        "type": "Create",
        "actor": actor.actor_id,
        "object": {"id": note_id, "type": "Note", "content": "Watched something"},
    }


class FlagTests(TestCase):
    def test_nothing_is_a_backfill_by_default(self):
        self.assertFalse(is_backfilling())

    def test_the_mark_is_lifted_even_when_the_work_fails(self):
        with self.assertRaises(ValueError), backfilling():
            raise ValueError("the import broke")

        self.assertFalse(is_backfilling())

    def test_one_backfill_inside_another_still_ends_a_backfill(self):
        with backfilling():
            with backfilling():
                self.assertTrue(is_backfilling())
            # A nested block that reset a boolean would leave the rest of the
            # outer import announcing every note it wrote.
            self.assertTrue(is_backfilling())
        self.assertFalse(is_backfilling())


class ActivityTests(TestCase):
    def setUp(self):
        self.user = get_user_model().objects.create_user("member", password="x")
        self.actor = self.user.fediactor

    def test_an_activity_written_in_a_backfill_is_marked(self):
        with backfilling():
            activity = FediActivity.objects.create(
                actor=self.actor,
                ap_id="https://example.test/a/1",
                type="Create",
                payload=a_note(self.actor),
            )

        self.assertTrue(activity.backfilled)

    def test_an_ordinary_activity_is_not(self):
        activity = FediActivity.objects.create(
            actor=self.actor,
            ap_id="https://example.test/a/2",
            type="Create",
            payload=a_note(self.actor),
        )

        self.assertFalse(activity.backfilled)

    def test_editing_a_marked_activity_later_does_not_unmark_it(self):
        with backfilling():
            activity = FediActivity.objects.create(
                actor=self.actor,
                ap_id="https://example.test/a/3",
                type="Create",
                payload=a_note(self.actor),
            )

        activity.type = "Update"
        activity.save(update_fields=["type", "payload"])
        activity.refresh_from_db()

        self.assertTrue(activity.backfilled)


class DeliveryTests(TestCase):
    def setUp(self):
        self.user = get_user_model().objects.create_user("member", password="x")
        self.actor = self.user.fediactor
        FediFollower.objects.create(
            actor=self.actor,
            remote_actor_id="https://peer.test/users/other",
            inbox="https://peer.test/users/other/inbox",
            state=FediFollower.ACCEPTED,
        )
        self.movie = Movie.objects.create(tmdb_id=1, title="Heat", overview="", tmdb_poster_path="")

    def test_a_viewing_logged_by_hand_is_delivered(self):
        # The fanout is queued on commit, which a test transaction never reaches
        # on its own — without this the muted case below would pass vacuously.
        with self.captureOnCommitCallbacks(execute=True):
            Watched.objects.create(user=self.user, movie=self.movie, watched_date=timezone.now())

        self.assertTrue(FediDelivery.objects.exists())

    def test_a_viewing_written_by_an_import_reaches_nobody(self):
        with self.captureOnCommitCallbacks(execute=True), backfilling():
            entry = Watched.objects.create(
                user=self.user, movie=self.movie, watched_date=timezone.now()
            )

        # The note exists and is the member's, which is what makes the history
        # readable on their account.
        self.assertIsNotNone(entry.activity)
        self.assertTrue(entry.ap_object_id)
        self.assertFalse(FediDelivery.objects.exists())

    def test_it_is_not_delivered_by_a_later_edit_either(self):
        with backfilling():
            entry = Watched.objects.create(
                user=self.user, movie=self.movie, watched_date=timezone.now()
            )

        # Outside the block this time: the mark is on the note, not on the
        # moment, so a correction made months later is still not an announcement.
        with self.captureOnCommitCallbacks(execute=True):
            entry.rating = 4.0
            entry.save()

        self.assertFalse(FediDelivery.objects.exists())

    def test_taking_an_imported_viewing_back_is_announced(self):
        with backfilling():
            entry = Watched.objects.create(
                user=self.user, movie=self.movie, watched_date=timezone.now()
            )
        note_id = entry.ap_object_id

        with self.captureOnCommitCallbacks(execute=True):
            entry.delete()

        # The only half of an imported note that travels. A peer never had it
        # delivered, but it reads the outbox and holds it all the same, and
        # nothing else will ever tell it the viewing is gone.
        delivery = FediDelivery.objects.get()
        self.assertEqual(delivery.activity.type, "Delete")
        self.assertEqual(delivery.activity.payload["object"], note_id)


class TimelineTests(TestCase):
    def setUp(self):
        self.user = get_user_model().objects.create_user("member", password="x")
        self.movie = Movie.objects.create(
            tmdb_id=2, title="Solaris", overview="", tmdb_poster_path=""
        )

    def test_an_import_does_not_fill_this_servers_public_feed(self):
        with backfilling():
            Watched.objects.create(user=self.user, movie=self.movie, watched_date=timezone.now())

        response = self.client.get(reverse("local_timeline"))

        self.assertNotContains(response, "Solaris")

    def test_a_viewing_logged_by_hand_is_on_it(self):
        Watched.objects.create(user=self.user, movie=self.movie, watched_date=timezone.now())

        response = self.client.get(reverse("local_timeline"))

        self.assertContains(response, "Solaris")

    def test_the_members_own_page_still_shows_what_was_imported(self):
        with backfilling():
            Watched.objects.create(user=self.user, movie=self.movie, watched_date=timezone.now())

        response = self.client.get(reverse("actor", args=[self.user.username]) + "?tab=activity")

        # The whole point of writing the notes: the history is on the account,
        # for anyone reading it — here and, through the outbox, on any peer.
        self.assertContains(response, "Solaris")

    def test_the_outbox_still_publishes_it(self):
        with backfilling():
            Watched.objects.create(user=self.user, movie=self.movie, watched_date=timezone.now())

        response = self.client.get(
            reverse("outbox", args=[self.user.username]) + "?page=1",
            headers={"accept": "application/activity+json"},
        )

        self.assertEqual(response.status_code, 200)
        self.assertEqual(len(response.json()["orderedItems"]), 1)
