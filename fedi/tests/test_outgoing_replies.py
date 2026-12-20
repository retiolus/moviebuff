"""Answering a post from this server, whoever published the post."""

import uuid
from unittest.mock import patch

from django.contrib.auth import get_user_model
from django.test import TestCase, override_settings
from django.urls import reverse
from django.utils import timezone

from fedi.audience import AS_PUBLIC
from fedi.models import FediActivity, FediActor, FediRemoteActivity, FediRemoteActor, FediReply
from fedi.services.replies import post_reply
from notifications.models import Notification

REMOTE_HOST = "peer.example"
REMOTE_ACTOR_ID = f"https://{REMOTE_HOST}/users/bob"


@override_settings(
    ACTIVITYPUB_ENABLED=True,
    ACTIVITYPUB_DOMAIN="https://example.com",
    ROOT_URLCONF="moviebuff.urls",
    CELERY_TASK_ALWAYS_EAGER=False,
)
class PostReplyTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        User = get_user_model()
        cls.user = User.objects.create_user(username="alice", password="pwd")
        cls.actor = FediActor.objects.get(user=cls.user)
        cls.peer = FediRemoteActor.objects.create(
            id=REMOTE_ACTOR_ID, username="bob", host=REMOTE_HOST, is_moviebuff=True
        )
        cls.note_id = f"https://{REMOTE_HOST}/notes/{uuid.uuid4()}"
        cls.row = FediRemoteActivity.objects.create(
            remote_actor=cls.peer,
            ap_id=f"https://{REMOTE_HOST}/act/{uuid.uuid4()}",
            type="Create",
            payload={
                "type": "Create",
                "actor": REMOTE_ACTOR_ID,
                "object": {
                    "id": cls.note_id,
                    "type": "Note",
                    "content": "hi",
                    "attributedTo": REMOTE_ACTOR_ID,
                    "to": [AS_PUBLIC],
                },
            },
        )

    def test_an_answer_is_kept_here_and_sent_to_the_server_that_holds_the_post(self):
        with (
            patch("fedi.tasks.send_to_actor.delay") as sent,
            self.captureOnCommitCallbacks(execute=True),
        ):
            reply = post_reply(self.actor, self.note_id, "good film")
        self.assertIsNotNone(reply)
        self.assertEqual(reply.parent_note_id, self.note_id)
        self.assertEqual(reply.author_actor_id, self.actor.actor_id)

        _actor_id, target, payload = sent.call_args.args
        self.assertEqual(target, REMOTE_ACTOR_ID)
        self.assertEqual(payload["type"], "Create")
        self.assertEqual(payload["object"]["inReplyTo"], self.note_id)
        self.assertIn("good film", payload["object"]["content"])
        self.assertEqual(payload["to"], [AS_PUBLIC])
        self.assertIn(REMOTE_ACTOR_ID, payload["cc"])

    def test_an_answer_says_the_language_its_author_wrote_it_in(self):
        with (
            patch("fedi.tasks.send_to_actor.delay") as sent,
            self.captureOnCommitCallbacks(execute=True),
        ):
            reply = post_reply(self.actor, self.note_id, "beau film", language="fr")
        note = sent.call_args.args[2]["object"]
        self.assertEqual(note["contentMap"], {"fr": note["content"]})
        self.assertEqual(reply.language, "fr")

        with (
            patch("fedi.tasks.send_to_actor.delay") as sent,
            self.captureOnCommitCallbacks(execute=True),
        ):
            post_reply(self.actor, self.note_id, "good film")
        self.assertNotIn("contentMap", sent.call_args.args[2]["object"])

    def test_what_somebody_types_is_words_and_never_markup(self):
        with (
            patch("fedi.tasks.send_to_actor.delay") as sent,
            self.captureOnCommitCallbacks(execute=True),
        ):
            post_reply(self.actor, self.note_id, "<script>alert(1)</script>")
        _actor_id, _target, payload = sent.call_args.args
        self.assertNotIn("<script>", payload["object"]["content"])
        self.assertIn("&lt;script&gt;", payload["object"]["content"])

    def test_an_answer_names_reaches_and_tells_whoever_its_words_mention(self):
        dan = get_user_model().objects.create_user(username="dan", password="pwd")
        carol = FediRemoteActor.objects.create(
            id="https://films.example/users/carol", username="carol", host="films.example"
        )
        with (
            patch("fedi.tasks.send_to_actor.delay") as sent,
            self.captureOnCommitCallbacks(execute=True),
        ):
            reply = post_reply(self.actor, self.note_id, "@dan @carol@films.example look #Totoro")

        note = reply.raw
        self.assertEqual(
            [(tag["type"], tag.get("href")) for tag in note["tag"]],
            [
                ("Mention", REMOTE_ACTOR_ID),
                ("Mention", dan.fediactor.actor_id),
                ("Mention", carol.id),
                ("Hashtag", "https://example.com/tags/totoro"),
            ],
        )
        self.assertEqual(
            note["cc"],
            [self.actor.followers_url, REMOTE_ACTOR_ID, dan.fediactor.actor_id, carol.id],
        )
        self.assertEqual(
            {call.args[1] for call in sent.call_args_list}, {REMOTE_ACTOR_ID, carol.id}
        )
        self.assertTrue(
            Notification.objects.filter(recipient=dan, kind=Notification.MENTION).exists()
        )

    def test_an_empty_answer_is_not_one(self):
        self.assertIsNone(post_reply(self.actor, self.note_id, "   "))

    def test_a_post_this_server_never_saw_cannot_be_answered(self):
        self.assertIsNone(post_reply(self.actor, "https://elsewhere.example/notes/1", "hello"))

    def test_answering_an_answer_of_ours_continues_its_thread_while_it_stands(self):
        mine = post_reply(self.actor, self.note_id, "first")
        carol = FediActor.objects.get(
            user=get_user_model().objects.create_user(username="carol", password="pwd")
        )

        theirs = post_reply(carol, mine.ap_id, "second")

        self.assertEqual(
            (theirs.parent_note_id, theirs.parent_reply, theirs.depth), (self.note_id, mine, 2)
        )
        FediReply.objects.filter(pk=mine.pk).update(deleted_at=timezone.now())
        self.assertIsNone(post_reply(carol, mine.ap_id, "third"))

    def test_an_answer_reaches_the_feeds_naming_the_post_it_answers(self):
        with patch("fedi.tasks.send_to_actor.delay"), self.captureOnCommitCallbacks(execute=True):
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
    @classmethod
    def setUpTestData(cls):
        User = get_user_model()
        cls.user = User.objects.create_user(username="alice", password="pwd")
        cls.peer = FediRemoteActor.objects.create(
            id=REMOTE_ACTOR_ID, username="bob", host=REMOTE_HOST, is_moviebuff=True
        )
        cls.note_id = f"https://{REMOTE_HOST}/notes/{uuid.uuid4()}"
        cls.row = FediRemoteActivity.objects.create(
            remote_actor=cls.peer,
            ap_id=f"https://{REMOTE_HOST}/act/{uuid.uuid4()}",
            type="Create",
            payload={
                "type": "Create",
                "actor": REMOTE_ACTOR_ID,
                "object": {
                    "id": cls.note_id,
                    "type": "Note",
                    "content": "hi",
                    "attributedTo": REMOTE_ACTOR_ID,
                    "to": [AS_PUBLIC],
                },
            },
        )
        cls.page = reverse("remote_note", args=[cls.row.id])

    def test_a_post_offers_a_box_to_whoever_may_use_it(self):
        self.assertContains(self.client.get(self.page), "Sign in to reply")
        self.client.force_login(self.user)
        response = self.client.get(self.page)
        self.assertContains(response, "Say something back")
        self.assertContains(response, reverse("reply_post"))

    def test_sending_one_puts_the_reader_back_on_the_words_they_wrote(self):
        self.client.force_login(self.user)
        with patch("fedi.tasks.send_to_actor.delay"), self.captureOnCommitCallbacks(execute=True):
            response = self.client.post(
                reverse("reply_post"),
                {"note_id": self.note_id, "content": "good film"},
            )
        self.assertEqual(response.status_code, 302)
        self.assertTrue(response["Location"].startswith(self.page))
        self.assertIn("#reply-", response["Location"])
        self.assertContains(self.client.get(self.page), "good film")

    def test_the_box_offers_the_language_of_the_readers_last_words(self):
        self.client.force_login(self.user)
        self.assertContains(self.client.get(self.page), '<option value="en" lang="en" selected>')

        with patch("fedi.tasks.send_to_actor.delay"), self.captureOnCommitCallbacks(execute=True):
            self.client.post(
                reverse("reply_post"),
                {"note_id": self.note_id, "content": "beau film", "language": "fr"},
            )

        self.assertEqual(FediReply.objects.get(author_username="alice").language, "fr")
        self.assertContains(self.client.get(self.page), '<option value="fr" lang="fr" selected>')

    def test_an_empty_one_is_refused_and_said_so(self):
        self.client.force_login(self.user)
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
