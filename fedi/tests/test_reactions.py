"""Liking and boosting a post, from this side of the wire."""

import uuid
from unittest.mock import patch

from django.contrib.auth import get_user_model
from django.test import TestCase, override_settings
from django.urls import reverse

from fedi.models import (
    FediActor,
    FediLike,
    FediMark,
    FediRemoteActivity,
    FediRemoteActor,
)
from fedi.selectors import reactions_for
from fedi.services.reactions import put_mark, take_mark

REMOTE_HOST = "peer.example"
REMOTE_ACTOR_ID = f"https://{REMOTE_HOST}/users/bob"


@override_settings(
    ACTIVITYPUB_ENABLED=True,
    ACTIVITYPUB_DOMAIN="https://example.com",
    ROOT_URLCONF="moviebuff.urls",
    CELERY_TASK_ALWAYS_EAGER=False,
)
class MarkTests(TestCase):
    def setUp(self):
        User = get_user_model()
        self.user = User.objects.create_user(username="alice", password="pwd")
        self.actor = FediActor.objects.get(user=self.user)
        self.peer = FediRemoteActor.objects.create(
            id=REMOTE_ACTOR_ID, username="bob", host=REMOTE_HOST, is_moviebuff=True
        )
        self.note_id = f"https://{REMOTE_HOST}/notes/{uuid.uuid4()}"
        FediRemoteActivity.objects.create(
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
                },
            },
        )

    def test_a_like_is_recorded_and_sent_to_whoever_wrote_the_post(self):
        with patch("fedi.tasks.send_to_actor.delay") as sent:
            mark = put_mark(self.actor, FediMark.LIKE, self.note_id)
        self.assertIsNotNone(mark)
        self.assertEqual(mark.kind, FediMark.LIKE)
        _actor_id, target, payload = sent.call_args.args
        self.assertEqual(target, REMOTE_ACTOR_ID)
        self.assertEqual(payload["type"], "Like")
        self.assertEqual(payload["object"], self.note_id)
        # Addressed to the one account it concerns, and to nobody else.
        self.assertEqual(payload["to"], [REMOTE_ACTOR_ID])

    def test_liking_twice_is_liking_once(self):
        with patch("fedi.tasks.send_to_actor.delay"):
            first = put_mark(self.actor, FediMark.LIKE, self.note_id)
            again = put_mark(self.actor, FediMark.LIKE, self.note_id)
        self.assertEqual(first.pk, again.pk)
        self.assertEqual(FediMark.objects.count(), 1)

    def test_taking_a_like_back_names_the_activity_that_made_it(self):
        with patch("fedi.tasks.send_to_actor.delay"):
            mark = put_mark(self.actor, FediMark.LIKE, self.note_id)
        made_by = mark.ap_id
        with patch("fedi.tasks.send_to_actor.delay") as sent:
            self.assertTrue(take_mark(self.actor, FediMark.LIKE, self.note_id))
        self.assertFalse(FediMark.objects.exists())
        _actor_id, _target, payload = sent.call_args.args
        self.assertEqual(payload["type"], "Undo")
        self.assertEqual(payload["object"]["id"], made_by)
        self.assertEqual(payload["object"]["type"], "Like")

    def test_there_is_nothing_to_take_back_from_a_post_never_marked(self):
        self.assertFalse(take_mark(self.actor, FediMark.LIKE, self.note_id))

    def test_a_boost_is_published_to_the_followers_and_carries_a_time(self):
        with (
            patch("fedi.tasks.send_to_actor.delay"),
            patch("fedi.utils.enqueue_fanout") as fanned,
        ):
            mark = put_mark(self.actor, FediMark.ANNOUNCE, self.note_id)
        self.assertIsNotNone(mark.activity)
        payload = mark.activity.payload
        self.assertEqual(payload["type"], "Announce")
        self.assertEqual(payload["object"], self.note_id)
        # A server handed an Announce with no time on it has nowhere to file it.
        self.assertIn("published", payload)
        self.assertIn(self.actor.followers_url, payload["cc"])
        self.assertTrue(fanned.called)

    def test_a_post_this_server_has_never_seen_cannot_be_marked(self):
        # Otherwise a form field would choose the address the server signs a
        # request to.
        self.assertIsNone(put_mark(self.actor, FediMark.LIKE, "https://elsewhere.example/notes/1"))
        self.assertFalse(FediMark.objects.exists())


@override_settings(
    ACTIVITYPUB_ENABLED=True,
    ACTIVITYPUB_DOMAIN="https://example.com",
    ROOT_URLCONF="moviebuff.urls",
)
class ReactionCountTests(TestCase):
    def setUp(self):
        User = get_user_model()
        self.user = User.objects.create_user(username="alice", password="pwd")
        self.actor = FediActor.objects.get(user=self.user)
        self.note_id = "https://example.com/notes/abc"

    def test_a_count_adds_what_peers_left_to_what_this_server_did(self):
        FediLike.objects.create(
            parent_note_id=self.note_id,
            ap_id=f"{REMOTE_ACTOR_ID}#likes/1",
            actor_id=REMOTE_ACTOR_ID,
        )
        FediMark.objects.create(
            actor=self.actor,
            kind=FediMark.LIKE,
            object_id=self.note_id,
            ap_id=f"{self.actor.actor_id}#likes/1",
        )
        tally = reactions_for([self.note_id], self.actor)[self.note_id]
        self.assertEqual(tally["likes"], 2)
        self.assertTrue(tally["liked"])
        self.assertEqual(tally["shares"], 0)
        self.assertFalse(tally["shared"])

    def test_a_reader_who_marked_nothing_is_told_so(self):
        FediMark.objects.create(
            actor=self.actor,
            kind=FediMark.LIKE,
            object_id=self.note_id,
            ap_id=f"{self.actor.actor_id}#likes/1",
        )
        tally = reactions_for([self.note_id], None)[self.note_id]
        self.assertEqual(tally["likes"], 1)
        self.assertFalse(tally["liked"])
        # Signed out, the numbers are shown and the controls are not.
        self.assertFalse(tally["can_act"])

    def test_a_page_of_posts_is_counted_in_a_fixed_number_of_queries(self):
        ids = [f"https://example.com/notes/{n}" for n in range(20)]
        # Three of the seven say who each post was written for: ours, a peer's,
        # an answer.
        with self.assertNumQueries(7):
            reactions_for(ids, self.actor)


@override_settings(
    ACTIVITYPUB_ENABLED=True,
    ACTIVITYPUB_DOMAIN="https://example.com",
    ROOT_URLCONF="moviebuff.urls",
)
class MarkViewTests(TestCase):
    def setUp(self):
        User = get_user_model()
        self.user = User.objects.create_user(username="alice", password="pwd")
        self.peer = FediRemoteActor.objects.create(
            id=REMOTE_ACTOR_ID, username="bob", host=REMOTE_HOST, is_moviebuff=True
        )
        self.note_id = f"https://{REMOTE_HOST}/notes/{uuid.uuid4()}"
        FediRemoteActivity.objects.create(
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
                },
            },
        )

    def like(self, **extra):
        return self.client.post(reverse("like_post"), {"note_id": self.note_id, **extra})

    def test_a_like_toggles_and_answers_with_the_new_count(self):
        self.client.login(username="alice", password="pwd")
        with patch("fedi.tasks.send_to_actor.delay"):
            response = self.client.post(
                reverse("like_post"),
                {"note_id": self.note_id},
                headers={"hx-request": "true"},
            )
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, "activity-actions")
        self.assertEqual(FediMark.objects.count(), 1)

        with patch("fedi.tasks.send_to_actor.delay"):
            self.client.post(
                reverse("like_post"),
                {"note_id": self.note_id},
                headers={"hx-request": "true"},
            )
        self.assertEqual(FediMark.objects.count(), 0)

    def test_without_script_the_reader_is_put_back_where_they_were(self):
        self.client.login(username="alice", password="pwd")
        with patch("fedi.tasks.send_to_actor.delay"):
            response = self.like(next="/local")
        self.assertRedirects(response, "/local", fetch_redirect_response=False)

    def test_a_stranger_cannot_mark_anything(self):
        response = self.like()
        self.assertEqual(response.status_code, 302)
        self.assertFalse(FediMark.objects.exists())

    def test_a_post_this_server_never_saw_is_not_marked_on_request(self):
        self.client.login(username="alice", password="pwd")
        response = self.client.post(
            reverse("like_post"), {"note_id": "https://elsewhere.example/notes/1"}
        )
        self.assertEqual(response.status_code, 404)
