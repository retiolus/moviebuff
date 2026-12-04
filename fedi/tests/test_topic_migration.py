"""Saying of every post already held whether it is about a film or a series."""

import importlib
import uuid

from django.apps import apps
from django.contrib.auth import get_user_model
from django.test import TestCase
from django.utils import timezone

from fedi.models import (
    FediActivity,
    FediFollowing,
    FediRemoteActivity,
    FediRemoteActor,
    FediRemoteList,
    FediRemoteListItem,
    FediReply,
)
from movies.models import Movie

settle = importlib.import_module("fedi.migrations.0048_whether_a_post_is_about_a_title").settle
settle_lists_and_recaps = importlib.import_module(
    "fedi.migrations.0089_lists_and_recaps_are_about_a_title"
).settle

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

    @staticmethod
    def shelf(total):
        envelope = {"id": "https://x.example/lists/1", "type": "Shelf", "totalItems": total}
        return {"relatedWith": [envelope]}

    def test_lists_holding_a_title_and_recaps_already_held_are_about_one_with_their_answers(self):
        ours = self.our_note(self.shelf(2))
        empty = self.our_note(self.shelf(0))
        recap = self.peer_note({"recap": {"year": 2025, "href": "https://peer.example/recap/k/"}})
        elsewhere = self.peer_note({"recap": {"year": 2025, "href": "https://else.example/r/"}})
        theirs, books = self.peer_note(self.shelf(9)), self.peer_note(self.shelf(9))
        film = Movie.objects.create(tmdb_id=603, title="The Matrix")
        for note_id, title in ((theirs, {"movie": film}), (books, {"unmatched": "other"})):
            kept = FediRemoteList.objects.create(
                remote_actor=self.peer,
                note_id=note_id,
                list_id=note_id,
                href=note_id,
                published=timezone.now(),
                updated=timezone.now(),
            )
            FediRemoteListItem.objects.create(list=kept, position=0, work_url=note_id, **title)
        answer = self.peer_note({"inReplyTo": ours})
        deeper = self.our_note({"inReplyTo": answer})
        FediFollowing.objects.create(
            actor=self.actor, remote_actor_id=PEER, state=FediFollowing.ACCEPTED
        )
        # A stranger's recap a member opened, kept for them alone.
        stranger = FediRemoteActor.objects.create(
            id="https://far.example/users/eve", username="eve", host="far.example"
        )
        opened = "https://far.example/notes/1"
        FediRemoteActivity.objects.create(
            remote_actor=stranger,
            ap_id=f"{opened}/create",
            type="Create",
            payload={
                "type": "Create",
                "object": {
                    "id": opened,
                    "type": "Note",
                    "recap": {"year": 2025, "href": "https://far.example/recap/k/"},
                },
            },
        )
        FediRemoteActivity.objects.update(about_a_title=False)
        FediActivity.objects.update(about_a_title=False)

        settle_lists_and_recaps(apps, None)

        about = {
            row.object_id: row.about_a_title
            for model in (FediRemoteActivity, FediActivity)
            for row in model.objects.all()
        }
        for note_id in (ours, recap, theirs, answer, deeper):
            self.assertTrue(about[note_id], note_id)
        for note_id in (empty, elsewhere, books, opened):
            self.assertFalse(about[note_id], note_id)
