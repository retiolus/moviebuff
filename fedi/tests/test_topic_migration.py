"""Saying of every post already held whether it is about a film or a series.

The columns are filled as a post is stored from now on; these are the posts
stored before they existed, settled once by ``fedi.0048``.
"""

import importlib
import uuid

from django.apps import apps
from django.contrib.auth import get_user_model
from django.test import TestCase
from django.utils import timezone

from fedi.models import FediActivity, FediRemoteActivity, FediRemoteActor, FediReply

settle = importlib.import_module("fedi.migrations.0048_whether_a_post_is_about_a_title").settle

PEER = "https://peer.example/actors/bob"


class SettleTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        cls.peer = FediRemoteActor.objects.create(
            id=PEER, username="bob", host="peer.example", is_moviebuff=True
        )
        user = get_user_model().objects.create_user(username="alice", password="pwd")
        profile = user.userprofile
        profile.fedi_enabled = True
        profile.save()
        cls.actor = user.fediactor

    def peer_note(self, obj):
        note_id = f"https://peer.example/notes/{uuid.uuid4()}"
        FediRemoteActivity.objects.create(
            remote_actor=self.peer,
            ap_id=f"https://peer.example/act/{uuid.uuid4()}",
            type="Create",
            payload={"type": "Create", "object": {"id": note_id, "type": "Note", **obj}},
        )
        return note_id

    def our_note(self, obj):
        note_id = f"https://example.com/notes/{uuid.uuid4()}"
        FediActivity.objects.create(
            actor=self.actor,
            ap_id=f"https://example.com/act/{uuid.uuid4()}",
            type="Create",
            payload={"type": "Create", "object": {"id": note_id, "type": "Note", **obj}},
        )
        return note_id

    def settled(self):
        """Forget what saving decided, and let the migration decide it again."""
        FediRemoteActivity.objects.update(answers="", about_a_title=False)
        FediActivity.objects.update(answers="", about_a_title=False)
        settle(apps, None)
        return {
            row.object_id: (row.answers, row.about_a_title)
            for model in (FediRemoteActivity, FediActivity)
            for row in model.objects.all()
        }

    def test_a_post_naming_a_film_in_its_tag_or_its_extension_is_about_one(self):
        tagged = self.peer_note({"tag": {"type": "Movie", "href": "https://peer.example/m/1"}})
        older = self.our_note({"movie": {"tmdb_id": 98}})
        chatter = self.peer_note({"tag": [{"type": "Mention", "href": PEER}]})

        rows = self.settled()

        self.assertTrue(rows[tagged][1])
        self.assertTrue(rows[older][1])
        self.assertFalse(rows[chatter][1])

    def test_an_answer_is_about_what_the_top_of_its_thread_is_about(self):
        film = self.our_note({"tag": [{"type": "TVShow", "href": "https://example.com/tv/1"}]})
        aside = self.peer_note({"inReplyTo": film})
        answer = self.our_note({"inReplyTo": aside + "/"})

        rows = self.settled()

        self.assertEqual(rows[answer], (aside, True))
        self.assertTrue(rows[aside][1])

    def test_an_answer_to_a_line_in_a_thread_is_about_the_post_the_thread_hangs_from(self):
        film = self.peer_note({"tag": [{"type": "Movie", "href": "https://peer.example/m/1"}]})
        FediReply.objects.create(
            parent_note_id=film,
            ap_id="https://third.example/notes/line",
            author_actor_id="https://third.example/users/carol",
            published=timezone.now(),
        )
        answer = self.peer_note({"inReplyTo": "https://third.example/notes/line"})
        elsewhere = self.peer_note({"inReplyTo": "https://third.example/notes/unheld"})

        rows = self.settled()

        self.assertTrue(rows[answer][1])
        self.assertFalse(rows[elsewhere][1])
