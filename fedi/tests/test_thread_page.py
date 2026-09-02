"""The conversation on a post's own page: its shape, its length, and its top.

One answer is drawn by one fragment wherever it is read, so what is tested here
is what only this page has: every answer rather than the last two, a box under
each of them, a cap on how far the indent goes, a page size, and the post this
one answers drawn above it.
"""

import uuid
from unittest.mock import patch

from django.contrib.auth import get_user_model
from django.core.cache import cache
from django.test import TestCase, override_settings
from django.utils import timezone

from fedi.models import FediActivity, FediActor, FediReply
from fedi.selectors import THREAD_INDENT_MAX, THREAD_PAGE_SIZE, flatten_thread

PEER = "https://peer.example/users/bob"


class Node:
    """One answer, as far as :func:`flatten_thread` is concerned."""

    def __init__(self, name, children=()):
        self.author_display_name = name
        self.author_username = name
        self.child_nodes = list(children)


class FlattenThreadTests(TestCase):
    def test_a_thread_is_walked_depth_first(self):
        # An answer is followed by what was said back to it, which is the order
        # the conversation happened in.
        rows = flatten_thread([Node("a", [Node("b")]), Node("c")])
        self.assertEqual([row.author_username for row in rows], ["a", "b", "c"])

    def test_the_indent_stops_at_two_columns(self):
        deep = Node("a", [Node("b", [Node("c", [Node("d")])])])
        levels = [row.level for row in flatten_thread([deep])]
        self.assertEqual(levels, [1, 2, THREAD_INDENT_MAX, THREAD_INDENT_MAX])

    def test_past_the_indent_the_answer_names_who_it_answers(self):
        # What the shape stops being able to say, the answer says in words.
        rows = flatten_thread([Node("a", [Node("b", [Node("c")])])])
        self.assertEqual([row.answers for row in rows], ["", "", "b"])


@override_settings(
    ACTIVITYPUB_ENABLED=True,
    ACTIVITYPUB_DOMAIN="https://example.com",
    ROOT_URLCONF="moviebuff.urls",
    CELERY_TASK_ALWAYS_EAGER=False,
)
class ThreadPageTests(TestCase):
    def setUp(self):
        cache.clear()
        User = get_user_model()
        self.user = User.objects.create_user(username="alice", password="pwd")
        profile = self.user.userprofile
        profile.fedi_enabled = True
        profile.save()
        self.actor = FediActor.objects.get(user=self.user)
        self.note_uuid = uuid.uuid4()
        self.note_id = self.post(self.note_uuid, "Watched it")
        self.page = f"/notes/{self.note_uuid}"

    def post(self, note_uuid, said, answers=""):
        """Store one post of ours, the way publishing one does."""
        note_id = f"https://example.com/notes/{note_uuid}"
        obj = {
            "id": note_id,
            "type": "Note",
            "content": said,
            "attributedTo": self.actor.actor_id,
        }
        if answers:
            obj["inReplyTo"] = answers
        FediActivity.objects.create(
            actor=self.actor,
            ap_id=f"https://example.com/activities/{uuid.uuid4()}",
            type="Create",
            visibility="public",
            payload={"type": "Create", "object": obj},
        )
        return note_id

    def answer(self, said, *, under=None, minutes_ago=10):
        ap_id = f"https://peer.example/replies/{uuid.uuid4()}"
        return FediReply.objects.create(
            parent_note_id=self.note_id,
            parent_reply=under,
            depth=(under.depth + 1) if under else 1,
            ap_id=ap_id,
            author_actor_id=PEER,
            author_display_name="bob",
            author_username="bob",
            content_html=f"<p>{said}</p>",
            published=timezone.now() - timezone.timedelta(minutes=minutes_ago),
            raw={"id": ap_id, "type": "Note", "attributedTo": PEER},
        )

    # --- what the page holds -------------------------------------------------

    def test_an_answer_names_the_server_its_author_is_on(self):
        self.answer("ca se voit")
        self.assertContains(self.client.get(self.page), "@bob@peer.example")

    def test_an_answer_carries_the_same_controls_a_post_does(self):
        answered = self.answer("ca se voit")
        self.client.login(username="alice", password="pwd")
        response = self.client.get(self.page)
        # Like and boost both post the answer's own address, and the menu
        # offers what a post's menu offers.
        self.assertContains(response, f'value="{answered.ap_id}"', count=2)
        self.assertContains(response, "Copy link")

    def test_a_thread_past_two_columns_names_who_was_answered(self):
        first = self.answer("one", minutes_ago=30)
        second = self.answer("two", under=first, minutes_ago=20)
        self.answer("three", under=second, minutes_ago=10)
        response = self.client.get(self.page)
        self.assertContains(response, "In reply to bob")
        # One column in for the second and the third alike: the indent stops,
        # and the line above the third says what it stopped saying.
        self.assertContains(response, "activity-reply is-nested", count=2)

    def test_a_reader_who_cannot_answer_is_sent_nowhere_from_the_post_s_page(self):
        # There is no box to open for them, and the page they would be sent to
        # is the page they are standing on.
        response = self.client.get(self.page)
        self.assertNotContains(response, f'href="{self.page}" title="Reply"')

    # --- how much of it -------------------------------------------------------

    def test_a_long_thread_is_cut_to_a_page_and_says_there_is_more(self):
        for n in range(THREAD_PAGE_SIZE + 5):
            self.answer(f"said {n}", minutes_ago=200 - n)
        response = self.client.get(self.page)
        self.assertContains(response, "said 0")
        self.assertNotContains(response, f"said {THREAD_PAGE_SIZE}")
        self.assertContains(response, "See more replies")

    def test_asking_for_the_next_page_shows_the_rest(self):
        for n in range(THREAD_PAGE_SIZE + 5):
            self.answer(f"said {n}", minutes_ago=200 - n)
        response = self.client.get(self.page, {"replies": 2})
        self.assertContains(response, f"said {THREAD_PAGE_SIZE}")
        self.assertNotContains(response, "See more replies")

    def test_a_page_number_nobody_should_have_typed_is_not_believed(self):
        self.answer("one")
        self.assertEqual(self.client.get(self.page, {"replies": "many"}).status_code, 200)
        self.assertEqual(self.client.get(self.page, {"replies": -3}).status_code, 200)

    # --- the post above it ----------------------------------------------------

    def test_the_post_this_one_answers_is_drawn_above_it(self):
        above = uuid.uuid4()
        self.post(above, "The first word")
        answering = uuid.uuid4()
        self.post(answering, "The second", answers=f"https://example.com/notes/{above}")
        response = self.client.get(f"/notes/{answering}")
        self.assertContains(response, "activity-ancestor")
        self.assertContains(response, "The first word")

    def test_a_post_that_answers_nothing_has_nothing_above_it(self):
        self.assertNotContains(self.client.get(self.page), "activity-ancestor")

    def test_a_post_answering_an_answer_is_left_with_the_line_it_carries(self):
        # What is above it is not a post and has no card of its own; drawing the
        # post the thread hangs from would put one author above a line naming
        # another.
        answered = self.answer("ca se voit")
        answering = uuid.uuid4()
        self.post(answering, "no it isn't", answers=answered.ap_id)
        self.assertNotContains(self.client.get(f"/notes/{answering}"), "activity-ancestor")

    # --- sending one ----------------------------------------------------------

    def test_a_scripted_send_answers_with_the_thread_and_the_count(self):
        self.client.login(username="alice", password="pwd")
        with patch("fedi.tasks.send_to_actor.delay"):
            response = self.client.post(
                "/posts/reply",
                {"note_id": self.note_id, "content": "So did I", "view": "page"},
                HTTP_HX_REQUEST="true",
            )
        self.assertContains(response, "So did I")
        self.assertContains(response, "activity-thread-list")
        # The strip of controls is swapped where it stands, count and all.
        self.assertContains(response, 'hx-swap-oob="true"')

    def test_a_scripted_send_from_a_feed_answers_with_the_preview(self):
        for n in range(4):
            self.answer(f"said {n}", minutes_ago=60 - n)
        self.client.login(username="alice", password="pwd")
        with patch("fedi.tasks.send_to_actor.delay"):
            response = self.client.post(
                "/posts/reply",
                {"note_id": self.note_id, "content": "So did I", "view": "feed"},
                HTTP_HX_REQUEST="true",
            )
        self.assertContains(response, "So did I")
        # The last two of five, not all of them.
        self.assertNotContains(response, "said 0")

    def test_a_scripted_send_deep_in_a_long_thread_shows_what_was_written(self):
        for n in range(THREAD_PAGE_SIZE + 2):
            self.answer(f"said {n}", minutes_ago=200 - n)
        self.client.login(username="alice", password="pwd")
        with patch("fedi.tasks.send_to_actor.delay"):
            response = self.client.post(
                "/posts/reply",
                {"note_id": self.note_id, "content": "the last word", "view": "page"},
                HTTP_HX_REQUEST="true",
            )
        self.assertContains(response, "the last word")

    def test_marking_an_answer_answers_with_the_answer_s_own_strip(self):
        answered = self.answer("ca se voit")
        self.client.login(username="alice", password="pwd")
        with patch("fedi.tasks.send_to_actor.delay"):
            response = self.client.post(
                "/posts/like",
                {"note_id": answered.ap_id, "next": self.page},
                HTTP_HX_REQUEST="true",
            )
        # The small strip an answer wears, not the large one a post wears.
        self.assertContains(response, "activity-reply-acts")
        self.assertContains(response, "activity-action-sm")
