"""Answering one answer rather than the post it hangs from."""

import uuid
from unittest.mock import patch

from django.contrib.auth import get_user_model
from django.test import TestCase, override_settings
from django.utils import timezone

from fedi.models import FediActivity, FediActor, FediReply

REMOTE_ACTOR_ID = "https://peer.example/users/bob"


def peer_answer(note_id, said="Loved it too"):
    """Store one answer a peer sent us, as the inbox would have stored it."""
    ap_id = f"https://peer.example/replies/{uuid.uuid4()}"
    return FediReply.objects.create(
        parent_note_id=note_id,
        ap_id=ap_id,
        author_actor_id=REMOTE_ACTOR_ID,
        author_display_name="bob",
        author_username="bob",
        content_html=f"<p>{said}</p>",
        published=timezone.now(),
        raw={"id": ap_id, "type": "Note", "attributedTo": REMOTE_ACTOR_ID},
    )


@override_settings(
    ACTIVITYPUB_ENABLED=True,
    ACTIVITYPUB_DOMAIN="https://example.com",
    ROOT_URLCONF="moviebuff.urls",
    CELERY_TASK_ALWAYS_EAGER=False,
)
class ThreadedReplyTests(TestCase):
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
                    "attributedTo": cls.actor.actor_id,
                },
            },
        )

    def setUp(self):
        self.client.force_login(self.user)

    def answer_the_answer(self, answered, **extra):
        with patch("fedi.tasks.send_to_actor.delay"):
            return self.client.post(
                "/posts/reply",
                {
                    "note_id": self.note_id,
                    "parent_reply": answered.id,
                    "content": "So did I",
                    **extra,
                },
            )

    def test_an_answer_can_hang_from_another_answer(self):
        answered = peer_answer(self.note_id)
        self.answer_the_answer(answered)
        mine = FediReply.objects.get(author_actor_id=self.actor.actor_id)
        self.assertEqual(mine.parent_reply_id, answered.id)
        self.assertEqual(mine.parent_note_id, self.note_id)
        self.assertEqual(mine.depth, 2)
        # What the wire says it answers is the answer, not the post above it.
        self.assertEqual(mine.in_reply_to, answered.ap_id)

    def test_naming_no_answer_still_answers_the_post(self):
        with patch("fedi.tasks.send_to_actor.delay"):
            self.client.post("/posts/reply", {"note_id": self.note_id, "content": "First"})
        mine = FediReply.objects.get(author_actor_id=self.actor.actor_id)
        self.assertIsNone(mine.parent_reply_id)
        self.assertEqual(mine.depth, 1)

    def test_an_answer_under_another_post_is_refused(self):
        # The hidden field is the caller's to edit, and without this a thread
        # anywhere on the server could be named.
        elsewhere = peer_answer("https://example.com/notes/2")
        self.assertEqual(self.answer_the_answer(elsewhere).status_code, 404)
        self.assertFalse(FediReply.objects.filter(author_actor_id=self.actor.actor_id).exists())

    def test_an_answer_that_was_taken_down_is_refused(self):
        answered = peer_answer(self.note_id)
        answered.deleted_at = timezone.now()
        answered.save()
        self.assertEqual(self.answer_the_answer(answered).status_code, 404)

    def test_the_thread_offers_a_box_under_each_answer(self):
        answered = peer_answer(self.note_id)
        response = self.client.get(f"/notes/{self.note_uuid}")
        # The switch the answer's own reply control throws, and the field that
        # says which answer the box under it is hanging from.
        self.assertContains(response, f'id="say-r{answered.id}"')
        self.assertContains(response, 'name="parent_reply"')

    def test_nobody_signed_in_is_offered_no_box(self):
        answered = peer_answer(self.note_id)
        self.client.logout()
        response = self.client.get(f"/notes/{self.note_uuid}")
        self.assertNotContains(response, f'id="say-r{answered.id}"')
        self.assertNotContains(response, 'name="parent_reply"')
