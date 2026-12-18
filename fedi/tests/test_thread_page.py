"""The conversation on a post's own page: its shape, its length, and its top."""

import uuid
from unittest.mock import patch

from django.contrib.auth import get_user_model
from django.test import SimpleTestCase, TestCase, override_settings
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


class FlattenThreadTests(SimpleTestCase):
    def test_a_thread_is_walked_depth_first(self):
        rows = flatten_thread([Node("a", [Node("b")]), Node("c")])
        self.assertEqual([row.author_username for row in rows], ["a", "b", "c"])

    def test_the_indent_stops_at_two_columns(self):
        deep = Node("a", [Node("b", [Node("c", [Node("d")])])])
        levels = [row.level for row in flatten_thread([deep])]
        self.assertEqual(levels, [1, 2, THREAD_INDENT_MAX, THREAD_INDENT_MAX])

    def test_past_the_indent_the_answer_names_who_it_answers(self):
        rows = flatten_thread([Node("a", [Node("b", [Node("c")])])])
        self.assertEqual([row.answers for row in rows], ["", "", "b"])


@override_settings(
    ACTIVITYPUB_ENABLED=True,
    ACTIVITYPUB_DOMAIN="https://example.com",
    ROOT_URLCONF="moviebuff.urls",
    CELERY_TASK_ALWAYS_EAGER=False,
)
class ThreadPageTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        User = get_user_model()
        cls.user = User.objects.create_user(username="alice", password="pwd")
        profile = cls.user.userprofile
        profile.fedi_enabled = True
        profile.save()
        cls.actor = FediActor.objects.get(user=cls.user)
        cls.note_uuid = uuid.uuid4()

    def setUp(self):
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

    def test_an_answer_names_the_server_its_author_is_on(self):
        self.answer("ca se voit")
        self.assertContains(self.client.get(self.page), "@bob@peer.example")

    def test_an_answer_carries_the_same_controls_a_post_does(self):
        answered = self.answer("ca se voit")
        self.client.force_login(self.user)
        response = self.client.get(self.page)
        self.assertContains(response, f'value="{answered.ap_id}"', count=2)
        self.assertContains(response, "Copy link")

    def test_a_thread_past_two_columns_names_who_was_answered(self):
        first = self.answer("one", minutes_ago=30)
        second = self.answer("two", under=first, minutes_ago=20)
        self.answer("three", under=second, minutes_ago=10)
        response = self.client.get(self.page)
        self.assertContains(response, "In reply to bob")
        self.assertContains(response, "activity-reply is-nested", count=2)

    def test_a_reader_who_cannot_answer_is_sent_nowhere_from_the_post_s_page(self):
        # There is no box to open for them, and the page they would be sent to
        # is the page they are standing on.
        response = self.client.get(self.page)
        self.assertNotContains(response, f'href="{self.page}" title="Reply"')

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

    def test_the_post_this_one_answers_is_drawn_above_it_whole(self):
        above = uuid.uuid4()
        self.post(above, "The first word " + " ".join(f"w{number}" for number in range(200)))
        answering = uuid.uuid4()
        self.post(answering, "The second", answers=f"https://example.com/notes/{above}")
        response = self.client.get(f"/notes/{answering}")
        self.assertContains(response, "activity-ancestor")
        self.assertContains(response, "The first word")
        self.assertNotContains(response, "long-text-fold")

    def test_a_post_that_answers_nothing_has_nothing_above_it(self):
        self.assertNotContains(self.client.get(self.page), "activity-ancestor")

    def test_a_post_answering_an_answer_is_left_with_the_line_it_carries(self):
        answered = self.answer("ca se voit")
        answering = uuid.uuid4()
        self.post(answering, "no it isn't", answers=answered.ap_id)
        self.assertNotContains(self.client.get(f"/notes/{answering}"), "activity-ancestor")

    def test_a_scripted_send_answers_with_the_thread_and_the_count(self):
        self.client.force_login(self.user)
        with patch("fedi.tasks.send_to_actor.delay"):
            response = self.client.post(
                "/posts/reply",
                {"note_id": self.note_id, "content": "So did I", "view": "page"},
                HTTP_HX_REQUEST="true",
            )
        self.assertContains(response, "So did I")
        self.assertContains(response, "activity-thread-list")
        self.assertContains(response, 'hx-swap-oob="true"')

    def test_a_scripted_send_from_a_feed_answers_with_the_preview(self):
        for n in range(4):
            self.answer(f"said {n}", minutes_ago=60 - n)
        self.client.force_login(self.user)
        with patch("fedi.tasks.send_to_actor.delay"):
            response = self.client.post(
                "/posts/reply",
                {"note_id": self.note_id, "content": "So did I", "view": "feed"},
                HTTP_HX_REQUEST="true",
            )
        self.assertContains(response, "So did I")
        self.assertNotContains(response, "said 0")

    def test_a_scripted_send_deep_in_a_long_thread_shows_what_was_written(self):
        for n in range(THREAD_PAGE_SIZE + 2):
            self.answer(f"said {n}", minutes_ago=200 - n)
        self.client.force_login(self.user)
        with patch("fedi.tasks.send_to_actor.delay"):
            response = self.client.post(
                "/posts/reply",
                {"note_id": self.note_id, "content": "the last word", "view": "page"},
                HTTP_HX_REQUEST="true",
            )
        self.assertContains(response, "the last word")

    def test_liking_an_answer_answers_with_the_answer_s_own_strip(self):
        answered = self.answer("ca se voit")
        self.client.force_login(self.user)
        with patch("fedi.tasks.send_to_actor.delay"):
            response = self.client.post(
                "/posts/like",
                {"note_id": answered.ap_id, "next": self.page},
                HTTP_HX_REQUEST="true",
            )
        self.assertContains(response, "activity-reply-acts")
        self.assertContains(response, "activity-action-sm")
