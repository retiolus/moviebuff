"""Taking one's own answer back."""

import uuid
from unittest.mock import patch

from django.contrib.auth import get_user_model
from django.test import TestCase, override_settings
from django.utils import timezone

from fedi.models import FediActivity, FediActor, FediReply
from fedi.selectors import strip_replies
from fedi.services.replies import (
    local_note_activity,
    post_reply,
    withdraw_reply,
)

PEER_ACTOR_ID = "https://peer.example/users/bob"
OTHER_ACTOR_ID = "https://other.example/users/carol"


@override_settings(
    ACTIVITYPUB_ENABLED=True,
    ACTIVITYPUB_DOMAIN="https://example.com",
    ROOT_URLCONF="moviebuff.urls",
    CELERY_TASK_ALWAYS_EAGER=False,
)
class WithdrawReplyTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        User = get_user_model()
        cls.user = User.objects.create_user(username="alice", password="pwd")
        profile = cls.user.userprofile
        profile.fedi_enabled = True
        profile.save()
        cls.actor = FediActor.objects.get(user=cls.user)
        cls.note_uuid = uuid.uuid4()
        cls.note_id = f"https://example.com/notes/{cls.note_uuid}"
        FediActivity.objects.create(
            actor=cls.actor,
            ap_id="https://example.com/activities/1",
            type="Create",
            visibility="public",
            payload={
                "type": "Create",
                "object": {
                    "id": cls.note_id,
                    "type": "Note",
                    "content": "Watched it",
                    "attributedTo": PEER_ACTOR_ID,
                },
            },
        )

    def setUp(self):
        self.client.force_login(self.user)

    def mine(self, said="So did I"):
        with patch("fedi.tasks.send_to_actor.delay"), self.captureOnCommitCallbacks(execute=True):
            return post_reply(self.actor, self.note_id, said)

    def theirs(self):
        ap_id = f"https://peer.example/replies/{uuid.uuid4()}"
        return FediReply.objects.create(
            parent_note_id=self.note_id,
            ap_id=ap_id,
            author_actor_id=PEER_ACTOR_ID,
            author_display_name="bob",
            author_username="bob",
            content_html="<p>Loved it too</p>",
            published=timezone.now(),
            raw={"id": ap_id, "type": "Note", "attributedTo": PEER_ACTOR_ID},
        )

    def test_an_answer_of_ours_can_be_taken_back(self):
        reply = self.mine()
        with patch("fedi.tasks.send_to_actor.delay"), self.captureOnCommitCallbacks(execute=True):
            self.assertTrue(withdraw_reply(self.actor, reply))
        reply.refresh_from_db()
        self.assertIsNotNone(reply.deleted_at)

    def test_the_post_that_published_it_stops_serving_the_words(self):
        # A peer walking our outbox would otherwise still be handed them.
        reply = self.mine()
        with patch("fedi.tasks.send_to_actor.delay"), self.captureOnCommitCallbacks(execute=True):
            withdraw_reply(self.actor, reply)
        published = FediActivity.objects.get(type="Create", payload__object__id=reply.ap_id)
        self.assertIsNotNone(published.deleted_at)

    def test_the_servers_it_was_sent_to_or_answered_from_are_told(self):
        reply = self.mine()
        answer = f"https://other.example/replies/{uuid.uuid4()}"
        FediReply.objects.create(
            parent_note_id=self.note_id,
            parent_reply=reply,
            parent_reply_ap_id=reply.ap_id,
            depth=2,
            ap_id=answer,
            author_actor_id=OTHER_ACTOR_ID,
            published=timezone.now(),
            raw={"id": answer, "type": "Note", "attributedTo": OTHER_ACTOR_ID},
        )
        with (
            patch("fedi.tasks.send_to_actor.delay") as sent,
            self.captureOnCommitCallbacks(execute=True),
        ):
            withdraw_reply(self.actor, reply)
        self.assertEqual(
            sorted(call.args[1] for call in sent.call_args_list), [OTHER_ACTOR_ID, PEER_ACTOR_ID]
        )
        payload = sent.call_args.args[2]
        self.assertEqual(payload["type"], "Delete")
        # A Tombstone and not a bare id: what a peer's inbox reads it as.
        self.assertEqual(payload["object"]["type"], "Tombstone")
        self.assertEqual(payload["object"]["id"], reply.ap_id)

    def test_somebody_else_s_answer_is_not_ours_to_take_back(self):
        theirs = self.theirs()
        self.assertFalse(withdraw_reply(self.actor, theirs))
        theirs.refresh_from_db()
        self.assertIsNone(theirs.deleted_at)

    def test_taking_the_same_one_back_twice_is_not_an_error(self):
        reply = self.mine()
        with (
            patch("fedi.tasks.send_to_actor.delay") as sent,
            self.captureOnCommitCallbacks(execute=True),
        ):
            withdraw_reply(self.actor, reply)
            self.assertTrue(withdraw_reply(self.actor, reply))
        self.assertEqual(sent.call_count, 1)

    def test_a_withdrawn_answer_leaves_the_thread(self):
        reply = self.mine()
        with patch("fedi.tasks.send_to_actor.delay"), self.captureOnCommitCallbacks(execute=True):
            self.client.post("/posts/reply/delete", {"reply": reply.id, "next": "/local"})
        response = self.client.get(f"/notes/{self.note_uuid}")
        self.assertNotContains(response, "So did I")

    def test_the_endpoint_refuses_an_answer_that_is_not_the_caller_s(self):
        theirs = self.theirs()
        response = self.client.post("/posts/reply/delete", {"reply": theirs.id})
        self.assertEqual(response.status_code, 404)
        theirs.refresh_from_db()
        self.assertIsNone(theirs.deleted_at)

    def test_the_endpoint_refuses_an_answer_that_is_not_there(self):
        self.assertEqual(self.client.post("/posts/reply/delete", {"reply": 9999}).status_code, 404)
        self.assertEqual(
            self.client.post("/posts/reply/delete", {"reply": "nonsense"}).status_code,
            404,
        )

    def test_only_ones_own_answers_are_offered_the_control(self):
        mine, theirs = self.mine(), self.theirs()
        strip_replies([mine, theirs], self.actor)
        self.assertTrue(mine.mine)
        self.assertFalse(theirs.mine)

    def test_the_thread_draws_the_control_on_ones_own_and_nowhere_else(self):
        self.mine()
        self.theirs()
        response = self.client.get(f"/notes/{self.note_uuid}")
        self.assertContains(response, "/posts/reply/delete", count=1)

    def test_a_delete_is_not_mistaken_for_the_post_it_withdraws(self):
        # It names its target as a Tombstone under the key the Create names the note under, so the
        # lookup must say which it wants.
        reply = self.mine()
        with patch("fedi.tasks.send_to_actor.delay"), self.captureOnCommitCallbacks(execute=True):
            withdraw_reply(self.actor, reply)
        self.assertIsNone(local_note_activity(reply.ap_id))
