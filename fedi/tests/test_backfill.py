"""Writing a member's past without announcing it.

A note made by an import has to be a real note — a peer reading the account
tomorrow finds the history there — and must reach nobody's feed today. Both
halves are tested, because getting either one wrong is invisible until it is a
thousand deliveries or a missing decade.
"""

from datetime import timedelta
from unittest.mock import patch

from django.contrib.auth import get_user_model
from django.test import SimpleTestCase, TestCase, override_settings
from django.urls import reverse
from django.utils import timezone

from fedi import tasks
from fedi.backfill import backfilling, is_backfilling
from fedi.models import FediActivity, FediDelivery, FediFollower
from fedi.services.list_notes import ListHeader, write_list_note
from movies.models import Movie, Watched


def a_note(actor, *, note_id="https://example.test/notes/1"):
    return {
        "id": "https://example.test/activities/1",
        "type": "Create",
        "actor": actor.actor_id,
        "object": {"id": note_id, "type": "Note", "content": "Watched something"},
    }


class FlagTests(SimpleTestCase):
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
    @classmethod
    def setUpTestData(cls):
        cls.user = get_user_model().objects.create_user("member", password="x")
        cls.actor = cls.user.fediactor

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
    @classmethod
    def setUpTestData(cls):
        cls.user = get_user_model().objects.create_user("member", password="x")
        cls.actor = cls.user.fediactor
        FediFollower.objects.create(
            actor=cls.actor,
            remote_actor_id="https://peer.test/users/other",
            inbox="https://peer.test/users/other/inbox",
            state=FediFollower.ACCEPTED,
        )
        cls.movie = Movie.objects.create(tmdb_id=1, title="Heat", overview="", tmdb_poster_path="")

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
    @classmethod
    def setUpTestData(cls):
        cls.user = get_user_model().objects.create_user("member", password="x")
        cls.movie = Movie.objects.create(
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


@override_settings(
    ACTIVITYPUB_ENABLED=True,
    ACTIVITYPUB_DOMAIN="https://example.com",
    ROOT_URLCONF="moviebuff.urls",
)
class ANewFollowerGetsEveryListTests(TestCase):
    """A list's post is dated by the list, so the newest posts may leave it out.

    A server that never had it drops each of its later edits, so the catch-up
    carries the account's lists whatever their age.
    """

    @classmethod
    def setUpTestData(cls):
        cls.user = get_user_model().objects.create_user("member", password="x")
        profile = cls.user.userprofile
        profile.fedi_enabled = True
        profile.save()
        cls.actor = cls.user.fediactor
        cls.follower = FediFollower.objects.create(
            actor=cls.actor,
            remote_actor_id="https://peer.test/users/other",
            inbox="https://peer.test/users/other/inbox",
            state=FediFollower.ACCEPTED,
        )
        cls.long_ago = timezone.now() - timedelta(days=200)

    def a_list(self, number, *, made, visibility="public"):
        header = ListHeader(
            url=f"https://example.com/lists/{number}/",
            items_url=f"https://example.com/lists/{number}/items",
            title=f"List {number}",
            description="",
            visibility=visibility,
            created_at=made,
            updated_at=made,
        )
        act, _ = write_list_note(
            owner=self.user,
            header=header,
            works=[],
            activity=None,
            note_uuid=None,
            announce=True,
        )
        return act

    def catch_up(self):
        with patch.object(tasks.deliver_activity, "apply_async") as queued:
            tasks.backfill_posts(self.follower.id)
        return [c.kwargs["args"][0] for c in queued.mock_calls]

    def test_the_sends_are_spaced_in_the_broker_without_holding_the_worker(self):
        for number in range(3):
            self.a_list(number, made=self.long_ago)

        with (
            patch.object(tasks.deliver_activity, "apply_async") as queued,
            patch.object(tasks.time, "sleep") as slept,
        ):
            tasks.backfill_posts(self.follower.id)

        slept.assert_not_called()
        countdowns = [c.kwargs.get("countdown") for c in queued.mock_calls]
        self.assertEqual(countdowns, [0, tasks.CATCH_UP_SPACING_S, 2 * tasks.CATCH_UP_SPACING_S])

    def test_a_new_follower_is_sent_every_list_whatever_its_age(self):
        old = self.a_list(1, made=self.long_ago)
        with backfilling():
            record = self.a_list(2, made=self.long_ago)
        for_followers = self.a_list(3, made=self.long_ago, visibility="followers")
        self.a_list(4, made=self.long_ago, visibility="direct")
        withdrawn = self.a_list(5, made=self.long_ago)
        FediActivity.objects.filter(pk=withdrawn.pk).update(deleted_at=timezone.now())

        sent = self.catch_up()

        self.assertTrue(record.backfilled)
        self.assertCountEqual(sent, [old.id, record.id, for_followers.id])

    def test_a_member_with_federation_off_sends_a_new_follower_nothing(self):
        self.a_list(1, made=timezone.now(), visibility="followers")
        profile = self.user.userprofile
        profile.fedi_enabled = False
        profile.save()

        self.assertEqual(self.catch_up(), [])

    def test_a_server_with_federation_off_sends_a_new_follower_nothing(self):
        self.a_list(1, made=timezone.now())

        with override_settings(ACTIVITYPUB_ENABLED=False):
            self.assertEqual(self.catch_up(), [])

    def test_the_slots_past_the_newest_posts_are_for_lists_only(self):
        movie = Movie.objects.create(tmdb_id=1, title="Heat", overview="", tmdb_poster_path="")
        Watched.objects.create(user=self.user, movie=movie, watched_date=self.long_ago)
        entry = FediActivity.objects.get(actor=self.actor, action="watched")
        FediActivity.objects.filter(pk=entry.pk).update(created_at=self.long_ago)
        listed = self.a_list(1, made=self.long_ago)

        self.assertEqual(self.catch_up(), [listed.id])

    def test_a_list_among_the_newest_posts_is_sent_once(self):
        recent = self.a_list(1, made=timezone.now())

        self.assertEqual(self.catch_up(), [recent.id])

    def test_at_most_fifty_lists_are_sent_most_recently_changed_first(self):
        movie = Movie.objects.create(tmdb_id=1, title="Heat", overview="", tmdb_poster_path="")
        Watched.objects.create(user=self.user, movie=movie, watched_date=timezone.now())
        entry = FediActivity.objects.get(actor=self.actor, action="watched")
        lists = []
        for number in range(tasks.LISTS_IN_CATCH_UP + 2):
            act = self.a_list(number, made=self.long_ago)
            changed = self.long_ago + timedelta(days=number % 7, minutes=number)
            FediActivity.objects.filter(pk=act.pk).update(updated_at=changed)
            lists.append((changed, act.id))
        changed_first = [act_id for _, act_id in sorted(lists, reverse=True)]

        sent = self.catch_up()

        self.assertEqual(sent, [entry.id, *changed_first[: tasks.LISTS_IN_CATCH_UP]])
