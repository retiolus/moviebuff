"""A member blocks or mutes an account, here or elsewhere, and what that cuts."""

import uuid
from unittest.mock import patch

from django.test import TestCase, override_settings
from django.utils import timezone

from fedi.actors.services import create_following
from fedi.models import (
    FediActivity,
    FediBlocking,
    FediFollower,
    FediFollowing,
    FediLike,
    FediMute,
    FediReaction,
    FediRemoteActivity,
    FediRemoteActor,
    FediReply,
)
from fedi.services.blocks import block, kept_apart, kept_from, mute, unblock, unmute
from fedi.services.reactions import put_reaction
from notifications.models import Notification
from notifications.selectors import group_stream, unread_count
from notifications.tests.harness import a_member, a_peer, a_post, deliver

BOB = "https://remote.example/users/bob"


@override_settings(
    ACTIVITYPUB_ENABLED=True,
    ACTIVITYPUB_DOMAIN="https://example.com",
    ROOT_URLCONF="moviebuff.urls",
)
class BlockingAPeerTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        cls.alice = a_member("alice")
        cls.actor = cls.alice.fediactor
        FediRemoteActor.objects.create(id=BOB, username="bob", host="remote.example")

    def both_ways(self):
        FediFollower.objects.create(
            actor=self.actor,
            remote_actor_id=BOB,
            inbox=f"{BOB}/inbox",
            follow_ap_id=f"{BOB}/follows/1",
            state=FediFollower.ACCEPTED,
        )
        FediFollowing.objects.create(
            actor=self.actor,
            remote_actor_id=BOB,
            follow_ap_id=f"{self.actor.actor_id}/follows/1",
            state=FediFollowing.ACCEPTED,
        )

    def block_bob(self):
        with (
            patch("fedi.tasks.send_to_actor.delay") as told,
            patch("fedi.tasks.send_undo_follow.delay") as undone,
            patch("fedi.tasks.deliver_activity.delay") as answered,
            self.captureOnCommitCallbacks(execute=True),
        ):
            blocking = block(self.actor, BOB)
        return blocking, told, undone, answered

    def test_a_block_ends_both_follows_and_tells_their_server(self):
        self.both_ways()

        blocking, told, undone, answered = self.block_bob()

        self.assertFalse(FediFollowing.objects.filter(actor=self.actor).exists())
        follower = FediFollower.objects.get(actor=self.actor, remote_actor_id=BOB)
        self.assertEqual(follower.state, FediFollower.BLOCKED)
        undone.assert_called_once()
        answered.assert_called_once()
        self.assertEqual(FediActivity.objects.get(type="Reject").payload["to"], [BOB])
        _sender, target, payload = told.call_args.args
        self.assertEqual(target, BOB)
        self.assertEqual(payload["type"], "Block")
        self.assertEqual(payload["object"], BOB)
        self.assertEqual(payload["actor"], self.actor.actor_id)
        self.assertEqual(payload["id"], blocking.block_ap_id)
        self.assertTrue(blocking.block_ap_id.startswith(f"{self.actor.actor_id}/blocks/"))

    def test_blocking_twice_sends_one_block(self):
        self.block_bob()
        _blocking, told, _undone, _answered = self.block_bob()

        told.assert_not_called()
        self.assertEqual(FediBlocking.objects.count(), 1)

    def test_what_they_raised_goes_with_the_block(self):
        Notification.objects.create(
            recipient=self.alice,
            kind="like",
            ap_id=f"{BOB}/likes/1",
            actor_id=BOB,
            group_key="like:x:1",
            group_opened_at="2026-10-25T10:00:00Z",
        )

        self.block_bob()

        self.assertFalse(Notification.objects.filter(recipient=self.alice).exists())

    def test_unblocking_sends_the_undo_of_the_block_it_sent(self):
        blocking, *_ = self.block_bob()

        with (
            patch("fedi.tasks.send_to_actor.delay") as told,
            self.captureOnCommitCallbacks(execute=True),
        ):
            self.assertTrue(unblock(self.actor, BOB))

        _sender, target, payload = told.call_args.args
        self.assertEqual(target, BOB)
        self.assertEqual(payload["type"], "Undo")
        self.assertEqual(payload["object"]["type"], "Block")
        self.assertEqual(payload["object"]["id"], blocking.block_ap_id)
        self.assertNotIn("@context", payload["object"])
        self.assertFalse(kept_apart(self.actor, BOB))

    def test_unblocking_gives_no_follow_back(self):
        self.both_ways()
        self.block_bob()

        with patch("fedi.tasks.send_to_actor.delay"), self.captureOnCommitCallbacks(execute=True):
            unblock(self.actor, BOB)

        self.assertFalse(FediFollowing.objects.filter(actor=self.actor).exists())

    def test_nobody_blocks_themselves(self):
        self.assertIsNone(block(self.actor, self.actor.actor_id))
        self.assertIsNone(mute(self.actor, self.actor.actor_id))

    def test_a_blocked_account_cannot_be_followed_until_unblocked(self):
        self.block_bob()

        self.assertIsNone(create_following(self.actor, BOB))

    def test_a_follow_from_a_blocked_account_is_refused(self):
        self.block_bob()

        with (
            patch("fedi.tasks.fetch_actor", return_value=a_peer(BOB)),
            patch("fedi.tasks.deliver_activity.delay"),
            self.captureOnCommitCallbacks(execute=True),
        ):
            deliver(
                {
                    "id": f"{BOB}/follows/2",
                    "type": "Follow",
                    "actor": BOB,
                    "object": self.actor.actor_id,
                },
                to="alice",
                signed_by=a_peer(BOB),
            )

        follower = FediFollower.objects.get(actor=self.actor, remote_actor_id=BOB)
        self.assertEqual(follower.state, FediFollower.BLOCKED)
        self.assertEqual(FediActivity.objects.filter(type="Reject").count(), 1)
        self.assertFalse(Notification.objects.filter(recipient=self.alice).exists())

    def test_a_slash_on_the_actor_does_not_get_round_a_block(self):
        note_id = a_post(self.alice)
        self.block_bob()

        with (
            patch("fedi.tasks.fetch_actor", return_value=a_peer(BOB)),
            patch("fedi.tasks.deliver_activity.delay"),
            self.captureOnCommitCallbacks(execute=True),
        ):
            for activity in (
                {"type": "Follow", "object": self.actor.actor_id},
                {"type": "Like", "object": note_id},
            ):
                deliver(
                    {"id": f"{BOB}/act/{uuid.uuid4()}", "actor": f"{BOB}/", **activity},
                    to="alice",
                    signed_by=a_peer(BOB),
                )

        self.assertFalse(FediFollower.objects.filter(state=FediFollower.ACCEPTED).exists())
        self.assertFalse(FediLike.objects.exists())

    def test_a_like_from_a_blocked_account_is_not_kept(self):
        note_id = a_post(self.alice)
        self.block_bob()

        deliver(
            {"id": f"{BOB}/likes/1", "type": "Like", "actor": BOB, "object": note_id},
            to="alice",
            signed_by=a_peer(BOB),
        )

        self.assertFalse(FediLike.objects.exists())
        self.assertFalse(Notification.objects.filter(recipient=self.alice).exists())

    def test_a_blocked_account_s_answers_are_refused_and_the_older_ones_read_by_nobody(self):
        note_id = a_post(self.alice)
        carol = a_member("carol")
        # Followed by somebody here, so the answer is offered to the thread twice.
        FediFollowing.objects.create(
            actor=carol.fediactor, remote_actor_id=BOB, state=FediFollowing.ACCEPTED
        )
        FediReply.objects.create(
            parent=FediActivity.objects.get(object_id=note_id, type="Create"),
            parent_note_id=note_id,
            ap_id=f"{BOB}/notes/before",
            author_actor_id=BOB,
            published=timezone.now(),
            audience="public",
        )
        self.block_bob()

        deliver(
            {
                "id": f"{BOB}/creates/after",
                "type": "Create",
                "actor": BOB,
                "to": ["https://www.w3.org/ns/activitystreams#Public"],
                "object": {
                    "id": f"{BOB}/notes/after",
                    "type": "Note",
                    "attributedTo": BOB,
                    "inReplyTo": note_id,
                    "content": "<p>Still here.</p>",
                    "to": ["https://www.w3.org/ns/activitystreams#Public"],
                },
            },
            to="carol",
            signed_by=a_peer(BOB),
        )

        self.assertFalse(FediReply.objects.filter(ap_id=f"{BOB}/notes/after").exists())
        self.assertFalse(FediReply.objects.readable_by(None).exists())
        self.assertFalse(FediReply.objects.readable_by(carol.fediactor).exists())
        self.assertFalse(Notification.objects.filter(recipient=self.alice).exists())

    def answer_from_bob(self, answered, *, to, number):
        public = "https://www.w3.org/ns/activitystreams#Public"
        deliver(
            {
                "id": f"{BOB}/creates/{number}",
                "type": "Create",
                "actor": BOB,
                "to": [public],
                "object": {
                    "id": f"{BOB}/notes/{number}",
                    "type": "Note",
                    "attributedTo": BOB,
                    "inReplyTo": answered,
                    "content": "<p>…</p>",
                    "to": [public],
                },
            },
            to=to,
            signed_by=a_peer(BOB),
        )

    def test_an_answer_to_a_blocker_s_answer_is_refused_even_from_a_followed_account(self):
        note_id = a_post(a_member("dana"))
        carol = a_member("carol")
        dave = a_member("dave")
        FediFollowing.objects.create(
            actor=dave.fediactor, remote_actor_id=BOB, state=FediFollowing.ACCEPTED
        )
        thread = FediActivity.objects.get(object_id=note_id, type="Create")
        carols = FediReply.objects.create(
            parent=thread,
            parent_note_id=note_id,
            ap_id=f"{carol.fediactor.actor_id}/notes/1",
            author_actor_id=carol.fediactor.actor_id,
            published=timezone.now(),
            audience="public",
        )
        FediReply.objects.create(
            parent=thread,
            parent_note_id=note_id,
            parent_reply=carols,
            ap_id=f"{BOB}/notes/before",
            author_actor_id=BOB,
            published=timezone.now(),
            audience="public",
            depth=2,
        )
        with (
            patch("fedi.tasks.send_to_actor.delay"),
            self.captureOnCommitCallbacks(execute=True),
        ):
            block(carol.fediactor, BOB)

        self.answer_from_bob(carols.ap_id, to="dave", number="nested")
        self.answer_from_bob(note_id, to="dave", number="direct")

        self.assertFalse(FediReply.objects.filter(ap_id=f"{BOB}/notes/nested").exists())
        self.assertTrue(FediReply.objects.filter(ap_id=f"{BOB}/notes/direct").exists())
        self.assertCountEqual(
            FediReply.objects.readable_by(None).values_list("ap_id", flat=True),
            [carols.ap_id, f"{BOB}/notes/direct"],
        )

    def test_a_post_of_an_account_one_blocked_cannot_be_liked(self):
        note_id = f"https://remote.example/notes/{uuid.uuid4()}"
        FediRemoteActivity.objects.create(
            remote_actor_id=BOB,
            ap_id=f"https://remote.example/act/{uuid.uuid4()}",
            type="Create",
            object_id=note_id,
            payload={
                "type": "Create",
                "actor": BOB,
                "object": {"id": note_id, "type": "Note", "attributedTo": BOB, "to": []},
            },
            audience="public",
        )
        self.block_bob()

        with patch("fedi.tasks.send_to_actor.delay"):
            self.assertIsNone(put_reaction(self.actor, FediReaction.LIKE, note_id))


@override_settings(
    ACTIVITYPUB_ENABLED=True,
    ACTIVITYPUB_DOMAIN="https://example.com",
    ROOT_URLCONF="moviebuff.urls",
)
class BlockingAMemberHereTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        cls.alice = a_member("alice")
        cls.bob = a_member("bob")

    def test_two_members_stop_following_each_other_and_nothing_is_sent(self):
        create_following(self.alice.fediactor, self.bob.fediactor.actor_id)
        create_following(self.bob.fediactor, self.alice.fediactor.actor_id)

        with (
            patch("fedi.tasks.send_to_actor.delay") as told,
            self.captureOnCommitCallbacks(execute=True),
        ):
            blocking = block(self.alice.fediactor, self.bob.fediactor.actor_id)

        told.assert_not_called()
        self.assertEqual(blocking.block_ap_id, "")
        self.assertFalse(FediFollowing.objects.exists())
        self.assertFalse(FediFollower.objects.exists())

    def test_the_blocker_s_own_answers_stay_in_the_thread_for_everyone_else(self):
        note_id = a_post(self.bob)
        FediReply.objects.create(
            parent=FediActivity.objects.get(object_id=note_id, type="Create"),
            parent_note_id=note_id,
            ap_id=f"{self.alice.fediactor.actor_id}/replies/1",
            author_actor_id=self.alice.fediactor.actor_id,
            published=timezone.now(),
            audience="public",
        )

        block(self.alice.fediactor, self.bob.fediactor.actor_id)

        self.assertTrue(FediReply.objects.readable_by(None).exists())
        self.assertTrue(FediReply.objects.readable_by(a_member("dan").fediactor).exists())
        self.assertFalse(FediReply.objects.readable_by(self.bob.fediactor).exists())

    def test_what_a_member_raised_is_not_shown_once_they_block_its_reader(self):
        Notification.objects.create(
            recipient=self.alice,
            kind=Notification.LIKE,
            ap_id=f"{self.bob.fediactor.actor_id}/likes/1",
            actor_id=self.bob.fediactor.actor_id,
            group_key="like:1",
            group_opened_at=timezone.now(),
        )
        self.assertEqual(unread_count(self.alice), 1)

        block(self.bob.fediactor, self.alice.fediactor.actor_id)

        self.assertFalse(group_stream(self.alice).exists())
        self.assertEqual(unread_count(self.alice), 0)

    def test_the_member_blocked_cannot_follow_answer_or_like_back(self):
        note_id = a_post(self.alice)
        block(self.alice.fediactor, self.bob.fediactor.actor_id)

        self.assertTrue(kept_apart(self.bob.fediactor, self.alice.fediactor.actor_id))
        self.assertIsNone(create_following(self.bob.fediactor, self.alice.fediactor.actor_id))
        self.assertIsNone(put_reaction(self.bob.fediactor, FediReaction.LIKE, note_id))


@override_settings(
    ACTIVITYPUB_ENABLED=True,
    ACTIVITYPUB_DOMAIN="https://example.com",
    ROOT_URLCONF="moviebuff.urls",
)
class MutingTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        cls.alice = a_member("alice")
        cls.actor = cls.alice.fediactor

    def test_a_mute_cuts_nothing_and_tells_nobody(self):
        FediFollower.objects.create(
            actor=self.actor, remote_actor_id=BOB, inbox=f"{BOB}/inbox", state="accepted"
        )

        with patch("fedi.tasks.send_to_actor.delay") as told:
            mute(self.actor, BOB)

        told.assert_not_called()
        self.assertEqual(FediFollower.objects.get().state, FediFollower.ACCEPTED)
        self.assertTrue(kept_from(self.actor, BOB))
        self.assertFalse(kept_apart(self.actor, BOB))

    def test_what_a_muted_account_does_raises_no_notification(self):
        note_id = a_post(self.alice)
        mute(self.actor, BOB)

        deliver(
            {"id": f"{BOB}/likes/1", "type": "Like", "actor": BOB, "object": note_id},
            to="alice",
            signed_by=a_peer(BOB),
        )

        self.assertTrue(FediLike.objects.exists())
        self.assertFalse(Notification.objects.filter(recipient=self.alice).exists())

    def test_what_a_muted_account_raised_before_is_not_shown_while_the_mute_stands(self):
        note_id = a_post(self.alice)
        deliver(
            {"id": f"{BOB}/likes/1", "type": "Like", "actor": BOB, "object": note_id},
            to="alice",
            signed_by=a_peer(BOB),
        )
        self.assertEqual(unread_count(self.alice), 1)

        mute(self.actor, BOB)

        self.assertFalse(group_stream(self.alice).exists())
        self.assertEqual(unread_count(self.alice), 0)
        unmute(self.actor, BOB)
        self.assertEqual(unread_count(self.alice), 1)

    def test_unmuting_hears_from_them_again(self):
        mute(self.actor, BOB)

        self.assertTrue(unmute(self.actor, BOB))
        self.assertFalse(unmute(self.actor, BOB))
        self.assertFalse(FediMute.objects.exists())
