"""The end of a conversation, shown under the post it happened under."""

import uuid
from datetime import timedelta

from django.contrib.auth import get_user_model
from django.test import TestCase, override_settings
from django.urls import reverse
from django.utils import timezone

from fedi.models import FediReply
from fedi.selectors import REPLY_PREVIEW, replies_under
from fedi.services.replies import post_reply
from movies.models import Movie
from movies.tests.factories import logged


def answer(note_id, said, *, minutes_ago, who="bob"):
    """Store one answer to a post, as though a peer had sent it."""
    return FediReply.objects.create(
        parent_note_id=note_id,
        ap_id=f"https://peer.example/replies/{uuid.uuid4()}",
        author_actor_id=f"https://peer.example/actors/{who}",
        author_display_name=who,
        author_username=who,
        content_html=f"<p>{said}</p>",
        published=timezone.now() - timedelta(minutes=minutes_ago),
    )


class RepliesUnderTests(TestCase):
    NOTE = "https://example.com/notes/1"
    OTHER = "https://example.com/notes/2"

    def test_only_the_last_few_are_read(self):
        for n in range(6):
            answer(self.NOTE, f"said {n}", minutes_ago=60 - n)
        under = replies_under([self.NOTE])[self.NOTE]
        self.assertEqual(len(under), REPLY_PREVIEW)

    def test_the_last_few_are_the_newest_and_are_handed_back_oldest_first(self):
        # The end of a conversation is the part worth showing; the order it is
        # read in is the other one.
        answer(self.NOTE, "first", minutes_ago=90)
        answer(self.NOTE, "second", minutes_ago=60)
        answer(self.NOTE, "third", minutes_ago=30)
        said = [r.content_html for r in replies_under([self.NOTE])[self.NOTE]]
        self.assertEqual(said, ["<p>second</p>", "<p>third</p>"])

    def test_each_post_is_cut_to_size_on_its_own(self):
        for n in range(4):
            answer(self.NOTE, f"here {n}", minutes_ago=60 - n)
        answer(self.OTHER, "there", minutes_ago=10)
        under = replies_under([self.NOTE, self.OTHER])
        self.assertEqual(len(under[self.NOTE]), REPLY_PREVIEW)
        self.assertEqual(len(under[self.OTHER]), 1)

    def test_an_answer_taken_down_is_not_one_of_them(self):
        answer(self.NOTE, "standing", minutes_ago=30)
        gone = answer(self.NOTE, "withdrawn", minutes_ago=10)
        gone.deleted_at = timezone.now()
        gone.save()
        under = replies_under([self.NOTE])[self.NOTE]
        self.assertEqual([r.content_html for r in under], ["<p>standing</p>"])

    def test_a_page_of_posts_nobody_answered_costs_nothing(self):
        self.assertEqual(replies_under([]), {})
        self.assertEqual(replies_under([self.NOTE]), {})


@override_settings(
    ACTIVITYPUB_ENABLED=True,
    ACTIVITYPUB_DOMAIN="https://example.com",
    ROOT_URLCONF="moviebuff.urls",
)
class ReplyBandTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        User = get_user_model()
        cls.user = User.objects.create_user(username="alice", password="pwd")
        profile = cls.user.userprofile
        profile.fedi_enabled = True
        profile.save()
        movie = Movie.objects.create(
            tmdb_id=1, title="The Movie", overview="", release_date="2020-01-01"
        )
        logged(user=cls.user, movie=movie, watched_date=timezone.now())
        cls.page = f"/users/{cls.user.username}?tab=activity"
        cls.note_id = cls.user.fediactor.activities.first().payload["object"]["id"]

    def test_a_post_nobody_answered_draws_no_thread(self):
        # The band is in the page so that a sent answer has somewhere to land,
        # and taken off it until there is one to put there.
        response = self.client.get(self.page)
        self.assertContains(response, "activity-thread is-empty")
        self.assertNotContains(response, "activity-thread-list")

    def test_a_post_somebody_answered_shows_what_was_said(self):
        answer(self.note_id, "Loved it too", minutes_ago=20)
        response = self.client.get(self.page)
        self.assertContains(response, "activity-thread")
        self.assertContains(response, "Loved it too")

    def test_the_box_is_offered_to_whoever_can_actually_send_one(self):
        answer(self.note_id, "Loved it too", minutes_ago=20)
        self.assertNotContains(self.client.get(self.page), "Say something back")
        self.client.force_login(self.user)
        self.assertContains(self.client.get(self.page), "Say something back")

    def test_the_box_is_offered_under_a_post_nobody_has_answered(self):
        # It is folded shut until the reply control is pressed, so offering it
        # costs the card nothing — and a conversation has to start somewhere.
        self.client.force_login(self.user)
        self.assertContains(self.client.get(self.page), "Say something back")

    def test_a_conversation_longer_than_the_card_says_where_the_rest_is(self):
        for n in range(5):
            answer(self.note_id, f"said {n}", minutes_ago=60 - n)
        response = self.client.get(self.page)
        self.assertContains(response, "See all 5 replies")

    def test_an_answer_drawn_as_a_card_of_its_own_leaves_the_way_to_it(self):
        # Left out of the preview under the post it answers, it would leave a
        # count beside the reply control and nothing under it.
        post_reply(self.user.fediactor, self.note_id, "Seen it twice")
        self.client.force_login(self.user)
        response = self.client.get(reverse("local_timeline"))
        self.assertContains(response, "Seen it twice", count=1)
        self.assertRegex(
            response.content.decode(),
            r'<div class="activity-thread"\s*>\s*<a class="activity-thread-more"[^>]*>\s*'
            r"See the one reply",
        )

    def test_a_conversation_the_card_holds_whole_points_nowhere_else(self):
        answer(self.note_id, "the only one", minutes_ago=20)
        self.assertNotContains(self.client.get(self.page), "See all")

    def test_an_answer_written_under_a_card_comes_back_to_that_card(self):
        answer(self.note_id, "Loved it too", minutes_ago=20)
        self.client.force_login(self.user)
        response = self.client.post(
            "/posts/reply",
            {"note_id": self.note_id, "content": "So did I", "next": self.page},
        )
        # Not to the post's own page: the reader was reading a feed.
        self.assertIn(self.page, response["Location"])
