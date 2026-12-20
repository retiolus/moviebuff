"""Nothing leaves this server before the transaction that wrote it commits."""

import uuid
from unittest.mock import patch

from django.db import transaction
from django.test import TestCase, TransactionTestCase, override_settings

from fedi.audience import AS_PUBLIC
from fedi.models import (
    FediActivity,
    FediDelivery,
    FediFollower,
    FediReaction,
    FediRemoteActivity,
    FediRemoteActor,
)
from fedi.services.notes import take_down_post
from fedi.services.reactions import put_reaction
from fedi.services.replies import post_reply, withdraw_reply
from fedi.utils import fan_out_after_commit
from notifications.tests.harness import a_member, a_post

PEER_HOST = "peer.example"
BOB = f"https://{PEER_HOST}/users/bob"
CAROL = "https://other.example/users/carol"


@override_settings(
    ACTIVITYPUB_ENABLED=True,
    ACTIVITYPUB_DOMAIN="https://example.com",
    ROOT_URLCONF="moviebuff.urls",
)
class SentAfterCommitTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        cls.alice = a_member("alice")
        cls.actor = cls.alice.fediactor
        FediFollower.objects.create(
            actor=cls.actor,
            remote_actor_id=CAROL,
            inbox=f"{CAROL}/inbox",
            state=FediFollower.ACCEPTED,
        )
        peer = FediRemoteActor.objects.create(id=BOB, username="bob", host=PEER_HOST)
        cls.bobs_note = f"https://{PEER_HOST}/notes/{uuid.uuid4()}"
        FediRemoteActivity.objects.create(
            remote_actor=peer,
            ap_id=f"{cls.bobs_note}/activity",
            type="Create",
            payload={
                "type": "Create",
                "actor": BOB,
                "to": [AS_PUBLIC],
                "object": {
                    "id": cls.bobs_note,
                    "type": "Note",
                    "content": "Watched it",
                    "attributedTo": BOB,
                    "to": [AS_PUBLIC],
                },
            },
        )

    def assert_sent_after_commit(self, act, *, told: list[str]):
        """Run ``act``: nothing leaves before the commit, then ``told`` and followers get it."""
        with (
            patch("fedi.tasks.send_to_actor.delay") as sent,
            patch("fedi.tasks.deliver_activity.delay") as fanned,
        ):
            with self.captureOnCommitCallbacks() as callbacks:
                result = act()

            sent.assert_not_called()
            fanned.assert_not_called()
            self.assertFalse(FediDelivery.objects.exists())

            for callback in callbacks:
                callback()

        self.assertEqual([call.args[1] for call in sent.call_args_list], told)
        self.assertEqual(FediDelivery.objects.get().follower.remote_actor_id, CAROL)
        fanned.assert_called_once()
        FediDelivery.objects.all().delete()
        return result

    def test_an_answer_waits_for_the_commit(self):
        self.assert_sent_after_commit(
            lambda: post_reply(self.actor, self.bobs_note, "So did I"), told=[BOB]
        )

    def test_an_answer_taken_back_waits_for_the_commit(self):
        with self.captureOnCommitCallbacks(), patch("fedi.tasks.send_to_actor.delay"):
            reply = post_reply(self.actor, self.bobs_note, "So did I")

        self.assert_sent_after_commit(lambda: withdraw_reply(self.actor, reply), told=[BOB])

    def test_a_boost_waits_for_the_commit(self):
        self.assert_sent_after_commit(
            lambda: put_reaction(self.actor, FediReaction.ANNOUNCE, self.bobs_note), told=[BOB]
        )

    def test_a_post_taken_down_waits_for_the_commit(self):
        with self.captureOnCommitCallbacks():
            note_id = a_post(self.alice)

        self.assert_sent_after_commit(
            lambda: take_down_post(self.actor, note_id, publish=True), told=[]
        )


def an_activity(actor, n: int) -> FediActivity:
    ap_id = f"https://example.com/activities/{n}"
    return FediActivity.objects.create(
        actor=actor, ap_id=ap_id, type="Create", payload={"id": ap_id, "type": "Create"}
    )


@override_settings(ACTIVITYPUB_ENABLED=True, ACTIVITYPUB_DOMAIN="https://example.com")
class OneFanoutPerCommitTests(TestCase):
    """An activity written several times before its commit is fanned out once, as it stands."""

    @classmethod
    def setUpTestData(cls):
        cls.actor = a_member("alice").fediactor
        cls.a = an_activity(cls.actor, 1)
        cls.b = an_activity(cls.actor, 2)

    def fanned(self, gesture) -> list[FediActivity]:
        with (
            patch("fedi.utils.enqueue_fanout") as fanout,
            self.captureOnCommitCallbacks(execute=True),
        ):
            gesture()
        return [call.args[0] for call in fanout.call_args_list]

    def test_each_activity_goes_once_however_often_it_was_written(self):
        def gesture():
            fan_out_after_commit(self.a)
            fan_out_after_commit(self.b)
            fan_out_after_commit(self.a)

        self.assertEqual(self.fanned(gesture), [self.a, self.b])

    def test_a_write_rolled_back_with_its_savepoint_leaves_the_others_to_go(self):
        def rolled_back():
            with transaction.atomic():
                fan_out_after_commit(self.a)
                transaction.set_rollback(True)

        def later_undone():
            fan_out_after_commit(self.a)
            rolled_back()

        def earlier_undone():
            rolled_back()
            fan_out_after_commit(self.a)

        for gesture in (later_undone, earlier_undone):
            with self.subTest(gesture=gesture.__name__):
                self.assertEqual(self.fanned(gesture), [self.a])

    def test_the_next_transaction_sends_it_again(self):
        first = self.fanned(lambda: fan_out_after_commit(self.a))

        self.assertEqual(first + self.fanned(lambda: fan_out_after_commit(self.a)), [self.a] * 2)


@override_settings(ACTIVITYPUB_ENABLED=True, ACTIVITYPUB_DOMAIN="https://example.com")
class OneFanoutPerRealCommitTests(TransactionTestCase):
    def setUp(self):
        actor = a_member("alice").fediactor
        self.a = an_activity(actor, 1)
        self.b = an_activity(actor, 2)
        fanout = patch("fedi.utils.enqueue_fanout")
        self.fanout = fanout.start()
        self.addCleanup(fanout.stop)

    def fanned(self) -> list[FediActivity]:
        return [call.args[0] for call in self.fanout.call_args_list]

    def test_a_commit_sends_each_activity_once(self):
        with transaction.atomic():
            fan_out_after_commit(self.a)
            fan_out_after_commit(self.b)
            fan_out_after_commit(self.a)

        self.assertEqual(self.fanned(), [self.a, self.b])

    def test_without_a_transaction_each_write_is_sent(self):
        fan_out_after_commit(self.a)
        fan_out_after_commit(self.a)

        self.assertEqual(self.fanned(), [self.a, self.a])
