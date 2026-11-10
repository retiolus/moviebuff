"""An answer is read by whoever it was written for, and nobody else.

Answers from other servers were kept with nothing saying who they were for:
one written for its author's followers showed under the post, on its author's
page and in the ``replies`` collection this server serves, to anyone.
"""

import json
import uuid

from django.contrib.auth import get_user_model
from django.test import TestCase, override_settings
from django.urls import reverse

from fedi.models import FediActivity, FediFollowing, FediReply
from fedi.selectors import replies_under, reply_counts
from fedi.services.replies import ingest_reply

PUBLIC = "https://www.w3.org/ns/activitystreams#Public"
BOB = "https://peer.example/users/bob"
BOB_FOLLOWERS = f"{BOB}/followers"


def bob():
    return {"id": BOB, "preferredUsername": "bob", "name": "Bob", "url": BOB}


@override_settings(
    ACTIVITYPUB_ENABLED=True,
    ACTIVITYPUB_DOMAIN="https://example.com",
    ROOT_URLCONF="moviebuff.urls",
)
class AnswerAudienceTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        User = get_user_model()
        cls.alice = User.objects.create_user("alice", password="pwd")
        cls.carol = User.objects.create_user("carol", password="pwd")
        for user in (cls.alice, cls.carol):
            profile = user.userprofile
            profile.fedi_enabled = True
            profile.save()
        cls.note_uuid = uuid.uuid4()
        cls.note_id = f"https://example.com/notes/{cls.note_uuid}"
        FediActivity.objects.create(
            actor=cls.alice.fediactor,
            ap_id=f"https://example.com/activities/{uuid.uuid4()}",
            type="Create",
            payload={
                "type": "Create",
                "object": {"id": cls.note_id, "type": "Note", "content": "Watched."},
            },
        )
        cls.counter = 0

    def answer(self, *, to, cc=()):
        self.counter += 1
        return ingest_reply(
            {
                "id": f"{BOB}/statuses/{self.counter}",
                "type": "Note",
                "attributedTo": BOB,
                "inReplyTo": self.note_id,
                "content": f"<p>answer {self.counter}</p>",
                "published": "2026-09-28T10:00:00Z",
                "to": list(to),
                "cc": list(cc),
            },
            author=bob(),
        )

    def follows_bob(self, user):
        FediFollowing.objects.create(
            actor=user.fediactor, remote_actor_id=BOB, state=FediFollowing.ACCEPTED
        )

    def readable(self, reply, user=None):
        actor = user.fediactor if user else None
        return FediReply.objects.readable_by(actor).filter(pk=reply.pk).exists()

    def test_who_an_answer_is_for_is_kept(self):
        self.assertEqual(self.answer(to=[PUBLIC]).audience, "public")
        self.assertEqual(self.answer(to=[BOB_FOLLOWERS], cc=[PUBLIC]).audience, "public")
        self.assertEqual(self.answer(to=[BOB_FOLLOWERS]).audience, "followers")
        self.assertEqual(self.answer(to=[self.alice.fediactor.actor_id]).audience, "direct")

    def test_a_public_answer_is_anyone_s(self):
        self.assertTrue(self.readable(self.answer(to=[PUBLIC])))

    def test_an_answer_for_followers_is_not_a_guest_s(self):
        self.assertFalse(self.readable(self.answer(to=[BOB_FOLLOWERS])))

    def test_nor_a_member_s_who_does_not_follow_its_author(self):
        self.assertFalse(self.readable(self.answer(to=[BOB_FOLLOWERS]), self.carol))

    def test_a_member_who_follows_its_author_reads_it(self):
        self.follows_bob(self.carol)

        self.assertTrue(self.readable(self.answer(to=[BOB_FOLLOWERS]), self.carol))

    def test_the_member_it_names_reads_it(self):
        """Mastodon's followers-only answer names the account answered in ``cc``."""
        reply = self.answer(to=[BOB_FOLLOWERS], cc=[self.alice.fediactor.actor_id])

        self.assertTrue(self.readable(reply, self.alice))
        self.assertFalse(self.readable(reply, self.carol))

    def test_a_direct_answer_is_only_for_whom_it_names(self):
        reply = self.answer(to=[self.alice.fediactor.actor_id])

        self.assertTrue(self.readable(reply, self.alice))
        self.follows_bob(self.carol)
        self.assertFalse(self.readable(reply, self.carol))

    def test_the_thread_under_a_post_and_its_count_show_only_what_may_be_read(self):
        self.answer(to=[PUBLIC])
        self.answer(to=[BOB_FOLLOWERS])

        self.assertEqual(len(replies_under([self.note_id]).get(self.note_id, [])), 1)
        self.assertEqual(reply_counts([self.note_id]), {self.note_id: 1})
        self.follows_bob(self.carol)
        self.assertEqual(reply_counts([self.note_id], self.carol.fediactor), {self.note_id: 2})

    def test_the_replies_collection_served_to_other_servers_is_public_only(self):
        public = self.answer(to=[PUBLIC])
        hidden = self.answer(to=[BOB_FOLLOWERS])

        response = self.client.get(
            reverse("note_replies", args=[self.note_uuid]),
            HTTP_ACCEPT="application/activity+json",
        )
        served = json.dumps(response.json())

        self.assertIn(public.ap_id, served)
        self.assertNotIn(hidden.ap_id, served)

    def test_an_edit_that_narrows_the_audience_is_followed(self):
        reply = self.answer(to=[PUBLIC])
        reply.raw = {**reply.raw, "to": [BOB_FOLLOWERS], "cc": []}
        reply.save(update_fields=["raw"])

        reply.refresh_from_db()
        self.assertEqual(reply.audience, "followers")
