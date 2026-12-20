"""Somebody answering a note of ours has to end up under that note."""

import json
from unittest.mock import patch

from django.contrib.auth import get_user_model
from django.test import RequestFactory, TestCase, override_settings
from django.urls import reverse

from fedi.models import FediActivity, FediReply
from fedi.selectors import reply_counts
from fedi.services.replies import post_reply
from fedi.tasks import process_inbox_activity
from fedi.tests.fakes import A_SIGNATURE
from fedi.views import inbox

AP_CT = 'application/ld+json; profile="https://www.w3.org/ns/activitystreams"'
STRANGER = "https://mamot.example/users/someone"
NOTE_ID = "https://example.com/notes/11111111-2222-3333-4444-555555555555"


def actor_doc(actor_id=STRANGER, username="someone", name="Someone"):
    return {
        "id": actor_id,
        "preferredUsername": username,
        "name": name,
        "url": f"{actor_id}/page",
        "icon": {"url": f"{actor_id}/avatar.png"},
    }


@override_settings(
    ACTIVITYPUB_ENABLED=True,
    ACTIVITYPUB_DOMAIN="https://example.com",
    ROOT_URLCONF="moviebuff.urls",
)
class IncomingReplyTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        # The inbox rate-limits per IP through the cache, which outlives a test: delivery would
        # depend on test order.
        User = get_user_model()
        cls.user = User.objects.create_user(username="alice", password="pwd")
        profile = cls.user.userprofile
        profile.fedi_enabled = True
        profile.save()
        cls.actor = cls.user.fediactor
        cls.note = FediActivity.objects.create(
            actor=cls.actor,
            ap_id="https://example.com/activity/1",
            type="Create",
            visibility="public",
            payload={
                "id": "https://example.com/activity/1",
                "type": "Create",
                "actor": cls.actor.actor_id,
                "object": {
                    "id": NOTE_ID,
                    "type": "Note",
                    "content": "Watched a movie.",
                },
            },
        )

    def deliver(self, activity, *, signer=None):
        req = RequestFactory().post(
            "/users/alice/inbox",
            json.dumps(activity),
            content_type=AP_CT,
            HTTP_SIGNATURE=A_SIGNATURE,
        )
        signer = signer or actor_doc()
        with (
            patch("fedi.tasks.verify_http_signature") as verify,
            patch("fedi.views.process_inbox_activity.delay") as queued,
        ):
            verify.return_value = (signer, f"{signer['id']}#main-key")
            queued.side_effect = lambda rec_id: process_inbox_activity(rec_id)
            return inbox(req, "alice")

    def reply_activity(self, ap_id, in_reply_to, content="C VRAI.", type="Create", **more):
        return {
            "id": f"{ap_id}/activity",
            "type": type,
            "actor": STRANGER,
            "object": {
                "id": ap_id,
                "type": "Note",
                "attributedTo": STRANGER,
                "content": content,
                "inReplyTo": in_reply_to,
                "published": "2026-08-11T18:10:26Z",
                "to": ["https://www.w3.org/ns/activitystreams#Public"],
                **more,
            },
        }

    def test_a_reply_from_a_stranger_is_kept_under_the_note(self):
        self.deliver(self.reply_activity("https://mamot.example/notes/1", NOTE_ID))

        reply = FediReply.objects.get()
        self.assertEqual(reply.parent_note_id, NOTE_ID)
        self.assertEqual(reply.parent, self.note)
        self.assertEqual(reply.depth, 1)
        self.assertIn("C VRAI.", reply.content_html)
        self.assertEqual(reply.author_actor_id, STRANGER)
        self.assertEqual(reply.author_display_name, "Someone")
        self.assertEqual(reply.author_avatar_url, f"{STRANGER}/avatar.png")

    def test_the_note_page_shows_it_and_counts_it(self):
        self.deliver(self.reply_activity("https://mamot.example/notes/1", NOTE_ID))

        page = self.client.get(reverse("note_object", args=[NOTE_ID.rsplit("/", 1)[-1]]))
        self.assertContains(page, "C VRAI.")
        self.assertContains(page, "1 reply")
        self.assertNotContains(page, "No replies yet")
        self.assertNotContains(page, "Partial conversation")

    def test_an_answer_to_an_answer_hangs_from_it(self):
        signer = {**actor_doc(), "inbox": f"{STRANGER}/inbox"}
        self.deliver(self.reply_activity("https://mamot.example/notes/1", NOTE_ID), signer=signer)
        theirs = FediReply.objects.get()
        bob = get_user_model().objects.create_user(username="bob", password="pwd")
        ours = post_reply(bob.fediactor, NOTE_ID, "Mine too.", parent_reply=theirs)
        # An answer of ours is a note of its own too: answering it continues the thread.
        for ap_id, answered in (
            ("https://mamot.example/notes/2", theirs.ap_id),
            ("https://mamot.example/notes/3", ours.ap_id),
        ):
            self.deliver(self.reply_activity(ap_id, answered, f"About {ap_id[-1]}."), signer=signer)

            nested = FediReply.objects.get(ap_id=ap_id)
            self.assertEqual(nested.parent_note_id, NOTE_ID)
            self.assertEqual(nested.parent_reply.ap_id, answered)
            self.assertEqual(nested.depth, FediReply.objects.get(ap_id=answered).depth + 1)

        # Bob's erasure reaches the server that answered him.
        self.assertTrue(bob.fediactor.addressed_inboxes.filter(inbox=f"{STRANGER}/inbox").exists())
        self.assertEqual(reply_counts([NOTE_ID, ours.ap_id]), {NOTE_ID: 4, ours.ap_id: 1})
        self.client.force_login(self.user)
        for page, count in ((NOTE_ID, "4 replies"), (ours.ap_id, "1 reply")):
            with self.subTest(page=page):
                response = self.client.get(reverse("note_object", args=[page.rsplit("/", 1)[-1]]))
                self.assertContains(response, "About 3.")
                self.assertContains(response, count)
                # Answering from the page redraws that page's part of the thread.
                self.assertContains(
                    response, f'<input type="hidden" name="note_id" value="{page}">', html=True
                )

    def test_a_conversation_we_are_not_part_of_is_not_ours_to_keep(self):
        self.deliver(
            self.reply_activity(
                "https://mamot.example/notes/9", "https://elsewhere.example/notes/7"
            )
        )
        self.assertEqual(FediReply.objects.count(), 0)

    def test_the_same_delivery_twice_leaves_one_reply(self):
        activity = self.reply_activity("https://mamot.example/notes/1", NOTE_ID)
        self.deliver(activity)
        self.deliver(activity)
        self.assertEqual(FediReply.objects.count(), 1)

    def test_a_reply_keeps_the_language_its_author_labelled_it_with(self):
        self.deliver(
            self.reply_activity(
                "https://mamot.example/notes/1", NOTE_ID, contentMap={"fr": "C VRAI."}
            )
        )
        self.assertEqual(FediReply.objects.get().language, "fr")

        self.deliver(
            self.reply_activity(
                "https://mamot.example/notes/1",
                NOTE_ID,
                "true",
                type="Update",
                contentMap={"en": "true"},
            )
        )
        self.assertEqual(FediReply.objects.get().language, "en")

    def test_an_edit_replaces_the_text(self):
        self.deliver(self.reply_activity("https://mamot.example/notes/1", NOTE_ID))
        self.deliver(
            self.reply_activity("https://mamot.example/notes/1", NOTE_ID, "c faux", type="Update")
        )

        reply = FediReply.objects.get()
        self.assertIn("c faux", reply.content_html)
        self.assertEqual(reply.edit_count, 1)

    def test_an_author_taking_their_words_back_is_obeyed(self):
        self.deliver(self.reply_activity("https://mamot.example/notes/1", NOTE_ID))
        self.deliver(
            {
                "id": "https://mamot.example/deletes/1",
                "type": "Delete",
                "actor": STRANGER,
                "object": {
                    "id": "https://mamot.example/notes/1",
                    "type": "Tombstone",
                },
            }
        )

        self.assertIsNotNone(FediReply.objects.get().deleted_at)
        page = self.client.get(reverse("note_object", args=[NOTE_ID.rsplit("/", 1)[-1]]))
        self.assertNotContains(page, "C VRAI.")

    def test_its_author_is_the_same_whatever_their_trailing_slash(self):
        self.deliver(self.reply_activity("https://mamot.example/notes/1", NOTE_ID))
        self.deliver(
            {
                "id": "https://mamot.example/deletes/1",
                "type": "Delete",
                "actor": f"{STRANGER}/",
                "object": {"id": "https://mamot.example/notes/1", "type": "Tombstone"},
            }
        )

        self.assertIsNotNone(FediReply.objects.get().deleted_at)

    def test_nobody_else_may_delete_it(self):
        self.deliver(self.reply_activity("https://mamot.example/notes/1", NOTE_ID))
        other = "https://mamot.example/users/nosy"
        self.deliver(
            {
                "id": f"{other}/deletes/1",
                "type": "Delete",
                "actor": other,
                "object": "https://mamot.example/notes/1",
            },
            signer=actor_doc(other, "nosy", "Nosy"),
        )

        self.assertIsNone(FediReply.objects.get().deleted_at)

    def test_an_answer_minted_on_another_server_is_not_kept(self):
        activity = self.reply_activity(
            "https://neodb.social/@someone@mamot.example/posts/1/", NOTE_ID
        )

        self.deliver(activity)

        self.assertFalse(FediReply.objects.exists())

    def test_an_answer_written_under_another_name_is_not_kept(self):
        activity = self.reply_activity("https://mamot.example/notes/1", NOTE_ID)
        activity["object"]["attributedTo"] = "https://mamot.example/users/nosy"

        self.deliver(activity)

        self.assertFalse(FediReply.objects.exists())

    def test_an_answer_naming_anothers_answer_leaves_it_as_it_was(self):
        self.deliver(self.reply_activity("https://mamot.example/notes/1", NOTE_ID))
        other = "https://mamot.example/users/nosy"
        taken = self.reply_activity("https://mamot.example/notes/1", NOTE_ID, "mine now", "Update")
        taken["actor"] = taken["object"]["attributedTo"] = other

        self.deliver(taken, signer=actor_doc(other, "nosy", "Nosy"))

        reply = FediReply.objects.get()
        self.assertEqual((reply.author_actor_id, reply.edit_count), (STRANGER, 0))
        self.assertIn("C VRAI.", reply.content_html)
