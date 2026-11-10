"""A peer's post held here is read, and passed on, only as far as it was written.

A post reaches this server for somebody — everyone, its author's followers, or
the accounts it names — and is stored once for all of them. Holding it is not
permission: a direct post to one member is in no other follower's feed and no
title's block of accounts you follow, the line above an answer opens only a post
its reader may read, nothing narrower than public is boosted, and an answer
reaches no wider than what it answers.
"""

import uuid
from unittest.mock import patch

from django.contrib.auth import get_user_model
from django.test import TestCase, override_settings
from django.urls import reverse

from fedi.answers import answering
from fedi.circle import circle_on
from fedi.models import (
    FediActivity,
    FediBoost,
    FediFollowing,
    FediReaction,
    FediRemoteActivity,
    FediRemoteActor,
    FediRemoteReview,
    FediReply,
    FediShare,
)
from fedi.selectors import post_page_for, reactions_for
from fedi.services.movies import upsert_remote_review
from fedi.services.reactions import NotOpenToAll, put_reaction
from fedi.services.remote_sync import delivered_blind, record_remote_activity
from fedi.services.replies import AnswerTooWide, ingest_reply, post_reply
from fedi.views import _answered_card
from movies.models import Movie
from notifications.models import Notification
from notifications.tests.harness import a_member

PEER = "https://peer.example/users/bob"
PUBLIC = "https://www.w3.org/ns/activitystreams#Public"
FOLLOWERS = f"{PEER}/followers"


@override_settings(
    ACTIVITYPUB_ENABLED=True,
    ACTIVITYPUB_DOMAIN="https://example.com",
    ROOT_URLCONF="moviebuff.urls",
)
class HeldForItsReadersTests(TestCase):
    """Alice and Dave follow bob; Carol follows nobody."""

    @classmethod
    def setUpTestData(cls):
        cls.peer = FediRemoteActor.objects.create(
            id=PEER, username="bob", display_name="Bob", host="peer.example", is_moviebuff=True
        )
        cls.alice = a_member("alice")
        cls.dave = a_member("dave")
        cls.carol = a_member("carol")
        for reader in (cls.alice, cls.dave):
            FediFollowing.objects.create(
                actor=reader.fediactor, remote_actor_id=PEER, state=FediFollowing.ACCEPTED
            )
        cls.movie = Movie.objects.create(tmdb_id=1, title="Gladiator")
        cls.counter = 0

    def note(self, *, to, cc=(), number=None, **extra):
        number = number or self.counter
        return {
            "id": f"{PEER}/notes/{number}",
            "type": "Note",
            "attributedTo": PEER,
            "content": f"<p>post {number}</p>",
            "published": "2026-10-20T10:00:00Z",
            "to": list(to),
            "cc": list(cc),
            "movieAction": "watched",
            "movie": {"tmdb_id": self.movie.tmdb_id},
            **extra,
        }

    def post(self, *, to, cc=(), kind="Create", number=None, **extra):
        self.counter += 1
        ap_id = f"{PEER}/act/{self.counter}"
        return FediRemoteActivity.objects.create(
            remote_actor=self.peer,
            ap_id=ap_id,
            type=kind,
            payload={
                "id": ap_id,
                "type": kind,
                "actor": PEER,
                "object": self.note(to=to, cc=cc, number=number, **extra),
            },
        )

    def to_alice(self):
        return self.post(to=[self.alice.fediactor.actor_id])

    @staticmethod
    def card(row):
        return f'data-item-key="{row.object_id}"'

    def feed(self, name, user=None):
        if user:
            self.client.force_login(user)
        return self.client.get(reverse(name))

    def test_a_direct_post_is_in_no_other_follower_s_subscribed_feed(self):
        row = self.to_alice()

        self.assertNotContains(self.feed("subscribed_timeline", self.dave), self.card(row))

    def test_the_member_it_names_reads_it_in_theirs(self):
        row = self.to_alice()

        self.assertContains(self.feed("subscribed_timeline", self.alice), self.card(row))

    def test_a_post_for_followers_is_in_a_follower_s_subscribed_feed(self):
        row = self.post(to=[FOLLOWERS])

        self.assertContains(self.feed("subscribed_timeline", self.dave), self.card(row))

    def test_an_edit_narrowing_a_post_takes_the_public_version_off_every_server_s_feed(self):
        public = self.post(to=[PUBLIC], cc=[FOLLOWERS], number=7)
        self.post(to=[FOLLOWERS], kind="Update", number=7)

        page = self.feed("network_timeline")

        self.assertNotContains(page, self.card(public))

    def test_nor_does_the_author_s_page_show_it_to_a_stranger(self):
        public = self.post(to=[PUBLIC], cc=[FOLLOWERS], number=7)
        self.post(to=[FOLLOWERS], kind="Update", number=7)
        self.client.force_login(self.carol)

        page = self.client.get(reverse("remote_profile", args=["peer.example", "bob"]))

        self.assertNotContains(page, self.card(public))

    def test_a_direct_entry_is_not_where_its_author_stands_for_their_followers(self):
        self.to_alice()

        self.assertEqual([row["actor_id"] for row in circle_on(self.movie, self.dave)], [])

    def test_an_entry_for_followers_is(self):
        self.post(to=[FOLLOWERS])

        self.assertEqual([row["actor_id"] for row in circle_on(self.movie, self.dave)], [PEER])

    def test_a_direct_review_is_not_counted_there_either(self):
        upsert_remote_review(self.peer, self.note(to=[self.alice.fediactor.actor_id], rating=4))

        self.assertEqual(circle_on(self.movie, self.dave), [])

    def answer_to(self, row):
        return {
            "id": f"https://elsewhere.example/notes/{uuid.uuid4()}",
            "type": "Note",
            "inReplyTo": row.object_id,
            "to": [PUBLIC],
        }

    def test_the_line_above_an_answer_does_not_open_a_post_its_reader_may_not_read(self):
        row = self.post(to=[FOLLOWERS])
        answer = self.answer_to(row)

        said = answering([answer], reader=self.carol)[answer["id"]]

        self.assertEqual(said["href"], row.object_id)
        self.assertEqual(said["note"], {})

    def test_it_opens_the_post_for_a_follower(self):
        row = self.post(to=[FOLLOWERS])
        answer = self.answer_to(row)

        said = answering([answer], reader=self.dave)[answer["id"]]

        self.assertEqual(said["href"], reverse("remote_note", args=[row.id]))

    def test_the_post_an_answer_answers_is_drawn_above_it_only_for_whoever_may_read_it(self):
        row = self.post(to=[FOLLOWERS])
        answer = self.answer_to(row)

        self.assertIsNone(_answered_card(answer, None))
        self.assertIsNone(_answered_card(answer, self.carol))
        self.assertIsNotNone(_answered_card(answer, self.dave))

    def test_a_post_for_followers_is_not_boosted(self):
        row = self.post(to=[FOLLOWERS])

        with self.assertRaises(NotOpenToAll):
            put_reaction(self.dave.fediactor, FediReaction.ANNOUNCE, row.object_id)
        self.assertFalse(FediActivity.objects.filter(type="Announce").exists())

    def test_an_unlisted_post_is(self):
        row = self.post(to=[FOLLOWERS], cc=[PUBLIC])

        with patch("fedi.tasks.send_to_actor.delay"), patch("fedi.utils.enqueue_fanout"):
            reaction = put_reaction(self.dave.fediactor, FediReaction.ANNOUNCE, row.object_id)

        self.assertIsNotNone(reaction)

    def test_a_follower_likes_a_post_for_followers(self):
        row = self.post(to=[FOLLOWERS])

        with patch("fedi.tasks.send_to_actor.delay"):
            reaction = put_reaction(self.dave.fediactor, FediReaction.LIKE, row.object_id)

        self.assertIsNotNone(reaction)

    def test_nobody_reacts_to_a_post_they_may_not_read(self):
        row = self.to_alice()

        self.assertIsNone(put_reaction(self.dave.fediactor, FediReaction.LIKE, row.object_id))
        self.assertIsNone(put_reaction(self.carol.fediactor, FediReaction.LIKE, row.object_id))

    def test_a_post_for_followers_is_not_answered_in_public(self):
        row = self.post(to=[FOLLOWERS])

        with self.assertRaises(AnswerTooWide):
            post_reply(self.dave.fediactor, row.object_id, "Same!", visibility="public")
        self.assertFalse(FediReply.objects.exists())

    def test_the_reply_form_says_why_rather_than_sending(self):
        row = self.post(to=[FOLLOWERS])
        self.client.force_login(self.dave)

        response = self.client.post(
            reverse("reply_post"),
            {"note_id": row.object_id, "content": "Same!", "visibility": "public"},
            follow=True,
        )

        self.assertContains(response, "more people than the post it answers")
        self.assertFalse(FediReply.objects.exists())

    def test_its_card_offers_no_boost(self):
        row = self.post(to=[FOLLOWERS])

        tally = reactions_for([row.object_id], self.dave.fediactor)[row.object_id]

        self.assertFalse(tally["open_to_all"])
        self.assertTrue(tally["can_act"])

    def test_a_public_post_offers_both(self):
        row = self.post(to=[PUBLIC])

        tally = reactions_for([row.object_id], self.dave.fediactor)[row.object_id]

        self.assertTrue(tally["open_to_all"])

    def answer_under(self, row):
        """A public answer from another account, kept in the thread under ``row``."""
        return FediReply.objects.create(
            parent_note_id=row.object_id,
            ap_id="https://elsewhere.example/notes/a1",
            author_actor_id="https://elsewhere.example/users/cleo",
            published="2026-10-20T11:00:00Z",
            raw={
                "id": "https://elsewhere.example/notes/a1",
                "type": "Note",
                "inReplyTo": row.object_id,
                "to": [PUBLIC],
            },
        )

    def test_a_public_answer_in_a_thread_under_a_post_for_followers_is_answered_no_wider(self):
        answer = self.answer_under(self.post(to=[FOLLOWERS]))

        with self.assertRaises(AnswerTooWide):
            post_reply(self.dave.fediactor, answer.ap_id, "Same!", visibility="public")
        tally = reactions_for([answer.ap_id], self.dave.fediactor)[answer.ap_id]
        self.assertTrue(tally["open_to_all"])
        self.assertEqual([value for value, _ in tally["reply_choices"]], ["followers", "direct"])

    def test_one_under_a_public_post_may_be_answered_in_public(self):
        answer = self.answer_under(self.post(to=[PUBLIC]))

        tally = reactions_for([answer.ap_id], self.dave.fediactor)[answer.ap_id]

        self.assertEqual(tally["reply_choices"][0][0], "public")

    def test_a_boost_made_before_the_post_narrowed_can_still_be_taken_back(self):
        row = self.post(to=[FOLLOWERS])
        FediReaction.objects.create(
            actor=self.dave.fediactor,
            kind=FediReaction.ANNOUNCE,
            object_id=row.object_id,
            ap_id="https://example.com/activities/boost",
        )
        self.client.force_login(self.dave)

        page = self.client.get(reverse("remote_note", args=[row.id]))

        self.assertContains(page, "Undo boost")

    def test_pressing_boost_on_a_post_since_narrowed_says_why(self):
        row = self.post(to=[FOLLOWERS])
        self.client.force_login(self.dave)

        page = self.client.post(reverse("boost_post"), {"note_id": row.object_id}, follow=True)

        self.assertEqual(page.status_code, 200)
        self.assertContains(page, "it can&#x27;t be boosted.")

    def test_a_reply_refused_from_a_scripted_box_asks_for_the_page_that_says_why(self):
        row = self.post(to=[FOLLOWERS])
        self.client.force_login(self.dave)

        response = self.client.post(
            reverse("reply_post"),
            {
                "note_id": row.object_id,
                "content": "Same!",
                "visibility": "public",
                "next": "/fedi/subscribed",
            },
            HTTP_HX_REQUEST="true",
        )

        self.assertEqual(response["HX-Redirect"], "/fedi/subscribed")

    def test_a_boosted_post_its_author_narrowed_since_leaves_a_stranger_s_feed(self):
        zed = FediRemoteActor.objects.create(
            id="https://peer.example/users/zed", username="zed", host="peer.example"
        )
        FediFollowing.objects.create(
            actor=self.carol.fediactor, remote_actor_id=zed.id, state=FediFollowing.ACCEPTED
        )
        public = self.post(to=[PUBLIC], number=7)
        FediBoost.objects.create(ap_id=f"{zed.id}/boosts/1", booster=zed, activity=public)
        self.post(to=[FOLLOWERS], kind="Update", number=7)

        self.assertNotContains(self.feed("subscribed_timeline", self.carol), self.card(public))

    def test_the_author_s_page_says_who_a_post_was_written_for(self):
        self.post(to=[FOLLOWERS])
        self.client.force_login(self.dave)

        page = self.client.get(reverse("remote_profile", args=["peer.example", "bob"]))

        self.assertContains(page, "bi-people-fill")

    def test_pasting_its_address_finds_it_only_for_whoever_may_read_it(self):
        row = self.post(to=[FOLLOWERS])

        self.assertIsNone(post_page_for(row.object_id, reader=None))
        self.assertIsNone(post_page_for(row.object_id, reader=self.carol))
        self.assertEqual(
            post_page_for(row.object_id, reader=self.dave), reverse("remote_note", args=[row.id])
        )

    def test_its_page_says_who_it_was_written_for(self):
        row = self.post(to=[FOLLOWERS])
        self.client.force_login(self.dave)

        page = self.client.get(reverse("remote_note", args=[row.id]))

        self.assertContains(page, "bi-people-fill")
        self.assertNotContains(page, "bi-globe2")

    def test_an_unlisted_post_s_page_is_kept_out_of_search_engines(self):
        row = self.post(to=[FOLLOWERS], cc=[PUBLIC])

        page = self.client.get(reverse("remote_note", args=[row.id]))

        self.assertEqual(page.status_code, 200)
        self.assertEqual(page["X-Robots-Tag"], "noindex")
        self.assertContains(page, "bi-unlock")

    def test_a_listed_one_s_is_not(self):
        row = self.post(to=[PUBLIC])

        page = self.client.get(reverse("remote_note", args=[row.id]))

        self.assertNotIn("X-Robots-Tag", page)

    def test_a_bare_note_in_a_create_for_followers_is_a_review_for_followers(self):
        record_remote_activity(
            PEER,
            {
                "id": f"{PEER}/act/bare",
                "type": "Create",
                "actor": PEER,
                "to": [FOLLOWERS],
                "object": {**self.note(to=(), number=99), "rating": 4},
            },
        )

        self.assertEqual(FediRemoteReview.objects.get().audience, "followers")

    def test_a_second_copy_names_both_readers(self):
        bare = {
            "id": f"{PEER}/act/blind",
            "type": "Create",
            "actor": PEER,
            "object": {"id": f"{PEER}/notes/blind", "type": "Note", "content": "psst"},
        }
        record_remote_activity(PEER, delivered_blind(bare, self.alice.fediactor.actor_id))

        record_remote_activity(PEER, delivered_blind(bare, self.dave.fediactor.actor_id))

        row = FediRemoteActivity.objects.get(ap_id=bare["id"])
        self.assertEqual(row.audience, "direct")
        self.assertEqual(
            row.addressees,
            f" {' '.join(sorted([self.alice.fediactor.actor_id, self.dave.fediactor.actor_id]))} ",
        )


@override_settings(
    ACTIVITYPUB_ENABLED=True,
    ACTIVITYPUB_DOMAIN="https://example.com",
    ROOT_URLCONF="moviebuff.urls",
)
class AnswersToOurNotesTests(TestCase):
    """Alice wrote a note here; bob answers it from another server."""

    @classmethod
    def setUpTestData(cls):
        User = get_user_model()
        cls.alice = User.objects.create_user("alice", password="pwd")
        cls.carol = User.objects.create_user("carol", password="pwd")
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

    def answer(self, *, to):
        self.counter += 1
        return ingest_reply(
            {
                "id": f"{PEER}/statuses/{self.counter}",
                "type": "Note",
                "attributedTo": PEER,
                "inReplyTo": self.note_id,
                "content": "<p>an answer</p>",
                "published": "2026-10-20T10:00:00Z",
                "to": list(to),
            },
            author={"id": PEER, "preferredUsername": "bob", "name": "Bob", "url": PEER},
        )

    def test_an_answer_written_to_somebody_else_tells_the_note_s_author_nothing(self):
        self.answer(to=[self.carol.fediactor.actor_id])

        self.assertFalse(Notification.objects.filter(recipient=self.alice).exists())

    def test_a_public_one_tells_them(self):
        self.answer(to=[PUBLIC])

        self.assertTrue(
            Notification.objects.filter(recipient=self.alice, kind=Notification.REPLY).exists()
        )

    def shares(self):
        return self.client.get(
            reverse("note_shares", args=[self.note_uuid]),
            HTTP_ACCEPT="application/activity+json",
        ).json()

    def boost(self, *, to):
        self.counter += 1
        FediShare.objects.create(
            parent_note_id=self.note_id,
            ap_id=f"{PEER}/boosts/{self.counter}",
            actor_id=PEER,
            raw={"type": "Announce", "object": self.note_id, "to": list(to)},
        )

    def test_a_boost_embedding_our_note_is_judged_by_its_own_addressing(self):
        self.counter += 1
        FediShare.objects.create(
            parent_note_id=self.note_id,
            ap_id=f"{PEER}/boosts/{self.counter}",
            actor_id=PEER,
            raw={
                "type": "Announce",
                "to": [FOLLOWERS],
                "object": {"id": self.note_id, "type": "Note", "to": [PUBLIC]},
            },
        )

        self.assertEqual(self.shares()["totalItems"], 0)

    def test_a_boost_made_for_its_author_s_followers_is_not_republished_in_shares(self):
        self.boost(to=[PUBLIC])
        self.boost(to=[FOLLOWERS])

        collection = self.shares()

        self.assertEqual(collection["totalItems"], 1)
        self.assertEqual(collection["items"][0]["to"], [PUBLIC])
