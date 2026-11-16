"""Letting go of peers' posts nothing here holds on to any more.

A post comes in because somebody follows its author, or because it says what a
followed account was answering, or because a profile was opened once. The
reason goes; the post stays. ``prune_remote_posts`` is what takes it down —
unless something here still holds on to it.
"""

import json
import uuid
from datetime import timedelta
from io import StringIO

from django.contrib.auth import get_user_model
from django.core.management import call_command
from django.test import TestCase
from django.utils import timezone

from fedi.models import (
    FediActivity,
    FediBoost,
    FediFollowing,
    FediReaction,
    FediRemoteActivity,
    FediRemoteActor,
    FediRemoteReview,
    FediReply,
)
from fedi.services.prune import orphans, prune
from movies.tests.test_logging import complete_movie

FRIEND = "https://peer.example/users/bob"
STRANGER = "https://third.example/users/carol"


class PruneTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        user = get_user_model().objects.create_user(username="alice", password="pwd")
        profile = user.userprofile
        profile.fedi_enabled = True
        profile.save()
        cls.actor = user.fediactor
        cls.friend = FediRemoteActor.objects.create(id=FRIEND, username="bob", host="peer.example")
        cls.stranger = FediRemoteActor.objects.create(
            id=STRANGER, username="carol", host="third.example"
        )
        FediFollowing.objects.create(
            actor=cls.actor, remote_actor_id=FRIEND, state=FediFollowing.ACCEPTED
        )

    def post(self, author, *, in_reply_to=None, days_ago=200, slash=""):
        """Store a peer's post that reached us ``days_ago`` days ago."""
        note_id = f"https://{author.host}/notes/{uuid.uuid4()}"
        obj = {"id": note_id + slash, "type": "Note", "content": "words"}
        if in_reply_to:
            obj["inReplyTo"] = in_reply_to
        row = FediRemoteActivity.objects.create(
            remote_actor=author,
            ap_id=f"https://{author.host}/act/{uuid.uuid4()}",
            type="Create",
            payload={"type": "Create", "object": obj},
        )
        FediRemoteActivity.objects.filter(pk=row.pk).update(
            created_at=timezone.now() - timedelta(days=days_ago)
        )
        return note_id

    def answer_here(self, in_reply_to):
        FediActivity.objects.create(
            actor=self.actor,
            ap_id=f"https://example.com/act/{uuid.uuid4()}",
            type="Create",
            payload={
                "type": "Create",
                "object": {
                    "id": f"https://example.com/notes/{uuid.uuid4()}",
                    "type": "Note",
                    "inReplyTo": in_reply_to,
                },
            },
        )

    def line_under(self, note_id, address="https://fourth.example/notes/line"):
        return FediReply.objects.create(
            parent_note_id=note_id,
            ap_id=address,
            author_actor_id="https://fourth.example/users/dan",
            published=timezone.now(),
        )

    def held(self, note_id):
        return FediRemoteActivity.objects.filter(object_id=note_id).exists()

    def test_a_stranger_s_post_nothing_holds_on_to_goes_with_what_hangs_from_it(self):
        note_id = self.post(self.stranger, slash="/")
        FediRemoteReview.objects.create(
            ap_id=note_id + "/", remote_actor=self.stranger, movie=complete_movie()
        )
        self.line_under(note_id)

        gone = prune(orphans())

        self.assertFalse(self.held(note_id))
        self.assertFalse(FediRemoteReview.objects.exists())
        self.assertFalse(FediReply.objects.exists())
        self.assertEqual(gone["posts"], 1)

    def test_a_stranger_s_post_addressed_to_a_member_stays(self):
        # A mention: the member's notification opens it here, as on Mastodon.
        note_id = self.post(self.stranger)
        row = FediRemoteActivity.objects.get(object_id=note_id)
        row.payload["object"]["to"] = [self.actor.actor_id]
        row.save()

        prune(orphans())

        self.assertTrue(self.held(note_id))

    def test_a_post_by_somebody_followed_stays(self):
        note_id = self.post(self.friend)

        self.assertNotIn(note_id, orphans())

    def test_a_strangers_row_naming_a_followed_post_does_not_take_it_down(self):
        note_id = f"https://peer.example/notes/{uuid.uuid4()}"
        for author, act in ((self.stranger, "third.example"), (self.friend, "peer.example")):
            FediRemoteActivity.objects.create(
                remote_actor=author,
                ap_id=f"https://{act}/act/{uuid.uuid4()}",
                type="Create",
                payload={"type": "Create", "object": {"id": note_id, "type": "Note"}},
            )
        FediRemoteReview.objects.create(
            ap_id=note_id, remote_actor=self.friend, movie=complete_movie()
        )
        FediRemoteActivity.objects.update(created_at=timezone.now() - timedelta(days=200))

        prune(orphans())

        self.assertTrue(FediRemoteActivity.objects.filter(remote_actor=self.friend).exists())
        self.assertTrue(FediRemoteReview.objects.exists())

    def test_a_post_by_somebody_we_asked_to_follow_stays(self):
        FediFollowing.objects.create(
            actor=self.actor, remote_actor_id=STRANGER, state=FediFollowing.PENDING
        )

        self.assertNotIn(self.post(self.stranger), orphans())

    def test_a_recent_post_stays_whoever_wrote_it(self):
        self.assertNotIn(self.post(self.stranger, days_ago=3), orphans())
        self.assertIn(self.post(self.stranger, days_ago=3), orphans(days=1))

    def test_a_post_a_member_liked_stays(self):
        note_id = self.post(self.stranger)
        FediReaction.objects.create(
            actor=self.actor, kind=FediReaction.LIKE, object_id=note_id, ap_id=f"{note_id}#like"
        )

        self.assertNotIn(note_id, orphans())

    def test_a_post_a_member_answered_stays_and_so_does_its_thread(self):
        top = self.post(self.stranger)
        middle = self.post(self.stranger, in_reply_to=top)
        self.answer_here(middle)

        found = orphans()

        self.assertNotIn(middle, found)
        self.assertNotIn(top, found)

    def test_what_a_followed_account_answered_stays(self):
        """It is what their post is about, and the card above it names it."""
        top = self.post(self.stranger)
        answered = self.post(self.stranger, in_reply_to=top)
        self.post(self.friend, in_reply_to=answered)

        found = orphans()

        self.assertNotIn(answered, found)
        self.assertNotIn(top, found)

    def test_an_answer_to_a_line_in_a_thread_keeps_the_post_it_hangs_from(self):
        top = self.post(self.stranger)
        line = self.line_under(top)
        self.post(self.friend, in_reply_to=line.ap_id)

        self.assertNotIn(top, orphans())

    def test_a_post_passed_on_by_somebody_followed_stays_and_by_a_stranger_goes(self):
        kept = self.post(self.stranger)
        dropped = self.post(self.stranger)
        other = FediRemoteActor.objects.create(
            id="https://fifth.example/users/eve", username="eve", host="fifth.example"
        )
        for booster, note_id in ((self.friend, kept), (other, dropped)):
            FediBoost.objects.create(
                ap_id=f"{booster.id}/boost/{uuid.uuid4()}",
                booster=booster,
                activity=FediRemoteActivity.objects.get(object_id=note_id),
            )

        found = orphans()

        self.assertNotIn(kept, found)
        self.assertIn(dropped, found)

    def test_a_dry_run_says_what_would_go_and_deletes_nothing(self):
        note_id = self.post(self.stranger)
        out = StringIO()

        call_command("prune_remote_posts", "--dry-run", stdout=out)

        said = json.loads(out.getvalue())
        self.assertEqual(said["posts"], 1)
        self.assertEqual(said["by_author"], {STRANGER: 1})
        self.assertTrue(self.held(note_id))

    def test_the_command_deletes_and_says_how_much(self):
        note_id = self.post(self.stranger)
        out = StringIO()

        call_command("prune_remote_posts", stdout=out)

        self.assertEqual(json.loads(out.getvalue())["posts"], 1)
        self.assertFalse(self.held(note_id))
