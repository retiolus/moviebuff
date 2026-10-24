"""Answering a post from this server, whoever published the post."""

import uuid
from unittest.mock import patch

from django.contrib.auth import get_user_model
from django.test import TestCase, override_settings
from django.urls import reverse

from fedi.audience import AS_PUBLIC
from fedi.models import FediActivity, FediActor, FediRemoteActivity, FediRemoteActor
from fedi.services.replies import post_reply

REMOTE_HOST = "peer.example"
REMOTE_ACTOR_ID = f"https://{REMOTE_HOST}/users/bob"


@override_settings(
    ACTIVITYPUB_ENABLED=True,
    ACTIVITYPUB_DOMAIN="https://example.com",
    ROOT_URLCONF="moviebuff.urls",
    CELERY_TASK_ALWAYS_EAGER=False,
)
class PostReplyTests(TestCase):
    def setUp(self):
        User = get_user_model()
        self.user = User.objects.create_user(username="alice", password="pwd")
        self.actor = FediActor.objects.get(user=self.user)
        self.peer = FediRemoteActor.objects.create(
            id=REMOTE_ACTOR_ID, username="bob", host=REMOTE_HOST, is_moviebuff=True
        )
        self.note_id = f"https://{REMOTE_HOST}/notes/{uuid.uuid4()}"
        self.row = FediRemoteActivity.objects.create(
            remote_actor=self.peer,
            ap_id=f"https://{REMOTE_HOST}/act/{uuid.uuid4()}",
            type="Create",
            payload={
                "type": "Create",
                "actor": REMOTE_ACTOR_ID,
                "object": {
                    "id": self.note_id,
                    "type": "Note",
                    "content": "hi",
                    "attributedTo": REMOTE_ACTOR_ID,
                    "to": [AS_PUBLIC],
                },
            },
        )

    def test_an_answer_is_kept_here_and_sent_to_the_server_that_holds_the_post(self):
        with patch("fedi.tasks.send_to_actor.delay") as sent:
            reply = post_reply(self.actor, self.note_id, "good film")
        self.assertIsNotNone(reply)
        self.assertEqual(reply.parent_note_id, self.note_id)
        self.assertEqual(reply.author_actor_id, self.actor.actor_id)

        _actor_id, target, payload = sent.call_args.args
        self.assertEqual(target, REMOTE_ACTOR_ID)
        self.assertEqual(payload["type"], "Create")
        self.assertEqual(payload["object"]["inReplyTo"], self.note_id)
        self.assertIn("good film", payload["object"]["content"])
        # Public, with whoever wrote the post named among the people it is for.
        self.assertEqual(payload["to"], [AS_PUBLIC])
        self.assertIn(REMOTE_ACTOR_ID, payload["cc"])

    def test_what_somebody_types_is_words_and_never_markup(self):
        with patch("fedi.tasks.send_to_actor.delay") as sent:
            post_reply(self.actor, self.note_id, "<script>alert(1)</script>")
        _actor_id, _target, payload = sent.call_args.args
        self.assertNotIn("<script>", payload["object"]["content"])
        self.assertIn("&lt;script&gt;", payload["object"]["content"])

    def test_an_empty_answer_is_not_one(self):
        self.assertIsNone(post_reply(self.actor, self.note_id, "   "))

    def test_a_post_this_server_never_saw_cannot_be_answered(self):
        self.assertIsNone(post_reply(self.actor, "https://elsewhere.example/notes/1", "hello"))

    def test_an_answer_reaches_the_feeds_naming_the_post_it_answers(self):
        with patch("fedi.tasks.send_to_actor.delay"):
            post_reply(self.actor, self.note_id, "good film")
        self.assertTrue(FediActivity.objects.filter(actor=self.actor).exists())
        body = self.client.get(reverse("local_timeline")).content.decode()
        self.assertIn("good film", body)
        self.assertIn("activity-answering", body)


@override_settings(
    ACTIVITYPUB_ENABLED=True,
    ACTIVITYPUB_DOMAIN="https://example.com",
    ROOT_URLCONF="moviebuff.urls",
)
class ReplyViewTests(TestCase):
    def setUp(self):
        User = get_user_model()
        self.user = User.objects.create_user(username="alice", password="pwd")
        self.peer = FediRemoteActor.objects.create(
            id=REMOTE_ACTOR_ID, username="bob", host=REMOTE_HOST, is_moviebuff=True
        )
        self.note_id = f"https://{REMOTE_HOST}/notes/{uuid.uuid4()}"
        self.row = FediRemoteActivity.objects.create(
            remote_actor=self.peer,
            ap_id=f"https://{REMOTE_HOST}/act/{uuid.uuid4()}",
            type="Create",
            payload={
                "type": "Create",
                "actor": REMOTE_ACTOR_ID,
                "object": {
                    "id": self.note_id,
                    "type": "Note",
                    "content": "hi",
                    "attributedTo": REMOTE_ACTOR_ID,
                    "to": [AS_PUBLIC],
                },
            },
        )
        self.page = reverse("remote_note", args=[self.row.id])

    def test_a_post_offers_a_box_to_whoever_may_use_it(self):
        self.assertContains(self.client.get(self.page), "Sign in to reply")
        self.client.login(username="alice", password="pwd")
        response = self.client.get(self.page)
        self.assertContains(response, "Say something back")
        self.assertContains(response, reverse("reply_post"))

    def test_sending_one_puts_the_reader_back_on_the_words_they_wrote(self):
        self.client.login(username="alice", password="pwd")
        with patch("fedi.tasks.send_to_actor.delay"):
            response = self.client.post(
                reverse("reply_post"),
                {"note_id": self.note_id, "content": "good film"},
            )
        self.assertEqual(response.status_code, 302)
        self.assertTrue(response["Location"].startswith(self.page))
        self.assertIn("#reply-", response["Location"])
        self.assertContains(self.client.get(self.page), "good film")

    def test_an_empty_one_is_refused_and_said_so(self):
        self.client.login(username="alice", password="pwd")
        response = self.client.post(
            reverse("reply_post"),
            {"note_id": self.note_id, "content": "  "},
            follow=True,
        )
        self.assertContains(response, "An empty reply says nothing")

    def test_a_stranger_cannot_answer_anything(self):
        response = self.client.post(
            reverse("reply_post"), {"note_id": self.note_id, "content": "hello"}
        )
        self.assertEqual(response.status_code, 302)
        self.assertNotContains(self.client.get(self.page), "hello")
