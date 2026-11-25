"""A post whose server spells its id with a slash on the end can still be acted on.

NeoDB ids end with ``/``: tables key the normalized spelling, the wire keeps the minted one.
"""

import uuid
from unittest.mock import patch

from django.contrib.auth import get_user_model
from django.test import TestCase, override_settings
from django.urls import reverse

from fedi.cards import build_card
from fedi.models import FediActor, FediReaction, FediRemoteActivity, FediRemoteActor, FediReply
from fedi.selectors import post_pages, reactions_for, strips_for
from fedi.services.reactions import known_post, put_reaction, take_reaction
from fedi.services.replies import post_reply

REMOTE_HOST = "eggplant.example"
REMOTE_ACTOR_ID = f"https://{REMOTE_HOST}/@bob@{REMOTE_HOST}/"


@override_settings(
    ACTIVITYPUB_ENABLED=True,
    ACTIVITYPUB_DOMAIN="https://example.com",
    ROOT_URLCONF="moviebuff.urls",
    CELERY_TASK_ALWAYS_EAGER=False,
)
class SlashSpelledNoteTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        User = get_user_model()
        cls.user = User.objects.create_user(username="alice", password="pwd")
        cls.actor = FediActor.objects.get(user=cls.user)
        cls.peer = FediRemoteActor.objects.create(
            id=REMOTE_ACTOR_ID, username="bob", host=REMOTE_HOST, is_moviebuff=False
        )
        cls.minted = f"https://{REMOTE_HOST}/@bob@{REMOTE_HOST}/posts/{uuid.uuid4().int}/"
        cls.note_id = cls.minted.rstrip("/")
        cls.note = {
            "id": cls.minted,
            "type": "Note",
            "content": "two stars",
            "attributedTo": REMOTE_ACTOR_ID,
            "url": f"https://{REMOTE_HOST}/@bob/posts/1/",
        }
        cls.row = FediRemoteActivity.objects.create(
            remote_actor=cls.peer,
            ap_id=f"{cls.minted}#create",
            type="Create",
            payload={"type": "Create", "actor": REMOTE_ACTOR_ID, "object": cls.note},
        )

    def test_the_copy_is_filed_under_the_normalized_spelling(self):
        self.row.refresh_from_db()
        self.assertEqual(self.row.object_id, self.note_id)
        self.assertEqual(self.row.payload["object"]["id"], self.minted)

    def test_the_post_is_known_under_either_spelling(self):
        self.assertIsNotNone(known_post(self.minted, reader=None))
        self.assertIsNotNone(known_post(self.note_id, reader=None))

    def test_a_like_is_filed_normalized_and_sent_as_minted(self):
        with (
            patch("fedi.tasks.send_to_actor.delay") as sent,
            self.captureOnCommitCallbacks(execute=True),
        ):
            like = put_reaction(self.actor, FediReaction.LIKE, self.minted)
        self.assertIsNotNone(like)
        self.assertEqual(like.object_id, self.note_id)
        _actor_id, target, payload = sent.call_args.args
        self.assertEqual(target, REMOTE_ACTOR_ID)
        self.assertEqual(payload["object"], self.minted)

        with (
            patch("fedi.tasks.send_to_actor.delay") as sent,
            self.captureOnCommitCallbacks(execute=True),
        ):
            self.assertTrue(take_reaction(self.actor, FediReaction.LIKE, self.minted))
        _actor_id, _target, undo = sent.call_args.args
        self.assertEqual(undo["type"], "Undo")
        self.assertEqual(undo["object"]["object"], self.minted)

    def test_a_boost_names_the_post_as_minted(self):
        with (
            patch("fedi.tasks.send_to_actor.delay") as sent,
            patch("fedi.utils.enqueue_fanout"),
            self.captureOnCommitCallbacks(execute=True),
        ):
            boost = put_reaction(self.actor, FediReaction.ANNOUNCE, self.minted)
        self.assertEqual(boost.object_id, self.note_id)
        self.assertEqual(boost.activity.payload["object"], self.minted)
        _actor_id, _target, payload = sent.call_args.args
        self.assertEqual(payload["object"], self.minted)

    def test_the_card_reads_the_like_back_under_its_own_address(self):
        with patch("fedi.tasks.send_to_actor.delay"), self.captureOnCommitCallbacks(execute=True):
            put_reaction(self.actor, FediReaction.LIKE, self.minted)
        card = build_card(
            self.note,
            reactions=reactions_for([self.note_id], self.actor).get(self.note_id),
        )
        self.assertEqual(card["note_id"], self.note_id)
        self.assertTrue(card["liked"])
        self.assertEqual(card["likes"], 1)
        self.assertEqual(card["origin_url"], self.note["url"])

    def test_the_page_here_is_found_under_the_normalized_address(self):
        self.assertEqual(
            post_pages([self.note_id]).get(self.note_id),
            reverse("remote_note", args=[self.row.id]),
        )

    def test_the_like_button_on_the_page_works(self):
        self.client.force_login(self.user)
        with patch("fedi.tasks.send_to_actor.delay"), self.captureOnCommitCallbacks(execute=True):
            response = self.client.post(
                reverse("like_post"),
                {"note_id": self.minted},
                headers={"hx-request": "true"},
            )
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, "is-on")
        self.assertEqual(FediReaction.objects.count(), 1)

        page = self.client.get(reverse("remote_note", args=[self.row.id]))
        self.assertEqual(page.status_code, 200)
        self.assertContains(page, 'aria-pressed="true"')

    def test_an_answer_is_filed_normalized_and_names_the_post_as_minted(self):
        with (
            patch("fedi.tasks.send_to_actor.delay") as sent,
            patch("fedi.utils.enqueue_fanout"),
            self.captureOnCommitCallbacks(execute=True),
        ):
            reply = post_reply(self.actor, self.minted, "agreed")
        self.assertIsNotNone(reply)
        self.assertEqual(reply.parent_note_id, self.note_id)
        _actor_id, target, payload = sent.call_args.args
        self.assertEqual(target, REMOTE_ACTOR_ID)
        self.assertEqual(payload["object"]["inReplyTo"], self.minted)

        page = self.client.get(reverse("remote_note", args=[self.row.id]))
        self.assertContains(page, "agreed")

    def test_answering_a_peers_answer_names_it_as_minted(self):
        minted_answer = f"{self.minted}replies/{uuid.uuid4().int}/"
        answer = FediReply.objects.create(
            parent_note_id=self.note_id,
            ap_id=minted_answer.rstrip("/"),
            author_actor_id=REMOTE_ACTOR_ID,
            author_username="bob",
            content_html="<p>hm</p>",
            in_reply_to=self.note_id,
            published="2026-09-01T00:00:00Z",
            raw={"id": minted_answer, "type": "Note", "attributedTo": REMOTE_ACTOR_ID},
        )
        with (
            patch("fedi.tasks.send_to_actor.delay") as sent,
            patch("fedi.utils.enqueue_fanout"),
            self.captureOnCommitCallbacks(execute=True),
        ):
            reply = post_reply(self.actor, self.minted, "why?", parent_reply=answer)
        self.assertEqual(reply.parent_reply_id, answer.id)
        _actor_id, _target, payload = sent.call_args.args
        self.assertEqual(payload["object"]["inReplyTo"], minted_answer)

    def test_a_review_row_holding_the_minted_id_still_gets_its_strip(self):
        # A film page keys its rows on the id the peer minted, slash and all.
        with patch("fedi.tasks.send_to_actor.delay"), self.captureOnCommitCallbacks(execute=True):
            put_reaction(self.actor, FediReaction.LIKE, self.minted)
        strip = strips_for([self.minted], self.actor)[self.minted]
        self.assertEqual(strip["note_id"], self.note_id)
        self.assertEqual(strip["permalink"], reverse("remote_note", args=[self.row.id]))
        self.assertTrue(strip["liked"])
        self.assertEqual(strip["likes"], 1)
