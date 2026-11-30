"""Every activity this server sends has an id that names a document that answers, and is
never handed to another activity.
"""

from unittest.mock import Mock, patch

from django.contrib.auth import get_user_model
from django.test import TestCase, override_settings
from django.urls import reverse
from django.utils import timezone

from fedi.actors.services import create_following
from fedi.models import FediActivity, FediFollower
from fedi.services.blocks import block, unblock
from fedi.tasks import answer_follow, send_undo_follow
from fedi.utils import undo_id
from movies.models import Movie
from movies.tests.factories import corrected, destroyed, logged

AP = "application/activity+json"
BOB = "https://remote.example/users/bob"


@override_settings(
    ACTIVITYPUB_ENABLED=True,
    ACTIVITYPUB_DOMAIN="https://example.com",
    ROOT_URLCONF="moviebuff.urls",
)
class ActivityIdsTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        cls.actor = get_user_model().objects.create_user("alice", password="pwd").fediactor

    def setUp(self):
        for task in ("send_follow", "send_undo_follow", "send_to_actor", "deliver_activity"):
            sent = patch(f"fedi.tasks.{task}.delay")
            sent.start()
            self.addCleanup(sent.stop)

    def assert_answers(self, activity_id):
        document = activity_id.partition("#")[0]
        with self.captureOnCommitCallbacks():
            response = self.client.get(document, HTTP_ACCEPT=AP)
        self.assertEqual(response.status_code, 200, activity_id)

    def test_a_follow_and_a_block_name_a_fragment_of_their_actor_an_answer_its_row(self):
        following = create_following(self.actor, BOB)
        blocking = block(self.actor, "https://remote.example/users/carol")
        follower = FediFollower.objects.create(
            actor=self.actor, remote_actor_id=BOB, state=FediFollower.ACCEPTED
        )
        answer_follow(self.actor, follower, "Accept")
        accept = FediActivity.objects.get(type="Accept")

        for activity_id, kind in (
            (following.follow_ap_id, "follows"),
            (blocking.block_ap_id, "blocks"),
        ):
            with self.subTest(kind=kind):
                self.assertTrue(activity_id.startswith(f"{self.actor.actor_id}#{kind}/"))
                self.assert_answers(activity_id)
        # An answer is kept in a row, and served at the address it was sent with.
        self.assertEqual(accept.payload["id"], accept.ap_id)
        self.assertTrue(accept.ap_id.startswith("https://example.com/activities/"))

    def test_an_undo_is_named_after_what_it_undoes_and_the_same_on_every_send(self):
        follow = f"{self.actor.actor_id}#follows/1"
        old_follow = f"{self.actor.actor_id}/follows/1"

        self.assertEqual(undo_id(self.actor, follow), undo_id(self.actor, follow))
        self.assertNotEqual(undo_id(self.actor, follow), undo_id(self.actor, old_follow))
        self.assertTrue(undo_id(self.actor, old_follow).startswith(f"{self.actor.actor_id}#undo/"))
        self.assert_answers(undo_id(self.actor, old_follow))

    def test_lifting_a_block_sends_an_undo_naming_it(self):
        blocking = block(self.actor, BOB)
        with patch("fedi.services.blocks._tell") as told:
            unblock(self.actor, BOB)

        undo = told.call_args.args[2]
        self.assertEqual(undo["id"], undo_id(self.actor, blocking.block_ap_id))
        self.assertEqual(undo["object"]["id"], blocking.block_ap_id)

    def test_an_unfollow_says_the_same_id_every_time_it_is_sent(self):
        follow = f"{self.actor.actor_id}#follows/1"
        sent = []
        for _ in range(2):
            with (
                patch("fedi.tasks.fetch_actor", return_value={"id": BOB, "inbox": f"{BOB}/inbox"}),
                patch("fedi.tasks.post_activity", return_value=Mock(status_code=202)) as posted,
            ):
                send_undo_follow(self.actor.id, BOB, follow)
            sent.append(posted.call_args.args[2]["id"])

        self.assertEqual(sent, [undo_id(self.actor, follow)] * 2)

    def test_a_post_a_member_deletes_is_withdrawn_at_an_address_that_answers(self):
        movie = Movie.objects.create(tmdb_id=2, title="Heat", release_date="1995-12-15")
        watched = logged(user=self.actor.user, movie=movie, watched_date=timezone.now())
        self.client.force_login(self.actor.user)
        with patch("fedi.utils.enqueue_fanout"):
            self.client.post(
                reverse("delete_activity", args=["alice"]), {"note_id": watched.ap_object_id}
            )

        withdrawal = FediActivity.objects.get(type="Delete")
        self.assertEqual(withdrawal.payload["id"], withdrawal.ap_id)
        self.assertEqual(self.client.get(withdrawal.ap_id, HTTP_ACCEPT=AP).status_code, 200)
        # A withdrawal is no post to open.
        self.assertEqual(self.client.get(withdrawal.ap_id).status_code, 404)


@override_settings(
    ACTIVITYPUB_ENABLED=True,
    ACTIVITYPUB_DOMAIN="https://example.com",
    ROOT_URLCONF="moviebuff.urls",
)
class ANoteKeepsItsCreateTests(TestCase):
    """Mastodon's spelling: the Create stays where it was, an edit and a withdrawal are fragments
    of the note.
    """

    @classmethod
    def setUpTestData(cls):
        cls.user = get_user_model().objects.create_user(username="alice", password="pwd")
        cls.movie = Movie.objects.create(tmdb_id=1, title="Her", release_date="2013-12-18")

    def read(self, activity_id):
        return self.client.get(activity_id, HTTP_ACCEPT=AP)

    def test_the_create_still_answers_after_edits_and_goes_once_withdrawn(self):
        watched = logged(user=self.user, movie=self.movie, watched_date=timezone.now())
        act = watched.activity
        created_as, note_id = act.ap_id, act.payload["object"]["id"]
        self.assertEqual(act.payload["id"], created_as)

        updates = []
        for rating in (3.0, 4.0):
            corrected(watched, rating=rating)
            act.refresh_from_db()
            self.assertEqual(act.ap_id, created_as)
            self.assertTrue(act.payload["id"].startswith(f"{note_id}#updates/"))
            updates.append(act.payload["id"])
        self.assertNotEqual(*updates)

        served = self.read(created_as).json()
        self.assertEqual((served["id"], served["type"]), (created_as, "Create"))
        self.assertEqual(served["object"]["rating"], 4.0)

        destroyed(watched)
        act.refresh_from_db()
        self.assertEqual(act.ap_id, created_as)
        self.assertEqual(act.payload["id"], f"{note_id}#delete")
        self.assertEqual(self.read(created_as).status_code, 410)
