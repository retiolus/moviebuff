"""What a card says above a reply, and how it gets what it needs to say it.

Three cases, and a card for each: the post is one of ours, the post is a peer's
that we hold, and the post is one this server has never seen. The third is the
common one — following somebody is not following everybody they talk to — and it
is what sends a task off to fetch the one post the reference is about.
"""

import time
import uuid
from unittest.mock import patch
from urllib.parse import urlparse

from django.contrib.auth import get_user_model
from django.test import TestCase, override_settings
from django.urls import reverse

from fedi.answers import (
    ANCESTORS_MAX,
    CHASED_PER_SITE,
    CHASED_S,
    absorb_answered_note,
    answering,
    chase_answered_note,
)
from fedi.audience import AS_PUBLIC, UNLISTED
from fedi.models import (
    FediActivity,
    FediFollowing,
    FediRemoteActivity,
    FediRemoteActor,
    FediReply,
)
from fedi.services.host_budget import NAMED_BUDGET
from fedi.services.remote_sync import record_remote_activity
from fedi.tests.fakes import resolving_publicly, streamed_answer

PEER = "https://peer.example/actors/bob"
PEER_HOST = "peer.example"
STRANGER = "https://mamot.example/users/someone"
STRANGER_NOTE = "https://mamot.example/notes/deadbeef"


def gladiator_tag():
    return {
        "type": "Movie",
        "name": "Gladiator (2000)",
        "href": "https://peer.example/movies/1",
    }


@override_settings(
    ACTIVITYPUB_ENABLED=True,
    ACTIVITYPUB_DOMAIN="https://example.com",
    ROOT_URLCONF="moviebuff.urls",
)
class AnsweredPostTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        cls.user = get_user_model().objects.create_user(username="alice", password="pwd")
        profile = cls.user.userprofile
        profile.fedi_enabled = True
        # Nobody follows themselves, and it is the reader's own answers this
        # feed has to be able to show.
        profile.feed_shows_own_posts = True
        profile.save()
        cls.actor = cls.user.fediactor
        FediRemoteActor.objects.create(
            id=PEER,
            username="bob",
            display_name="Bob",
            host=PEER_HOST,
            is_moviebuff=True,
        )
        FediFollowing.objects.create(
            actor=cls.actor, remote_actor_id=PEER, state=FediFollowing.ACCEPTED
        )

    def setUp(self):
        self.client.force_login(self.user)

    # --- what the tests write -------------------------------------------------

    def peer_post(self, content="<p>Gladiator was worth it</p>", tag=None):
        """Store a post of the followed peer's and return its note address."""
        note_id = f"https://peer.example/notes/{uuid.uuid4()}"
        record_remote_activity(
            PEER,
            {
                "id": f"https://peer.example/act/{uuid.uuid4()}",
                "type": "Create",
                "actor": PEER,
                "object": {
                    "id": note_id,
                    "type": "Note",
                    "attributedTo": PEER,
                    "content": content,
                    "tag": [tag] if tag else [],
                },
            },
        )
        return note_id

    def own_post(self, content, tag=None):
        """Store a post of the reader's own and return its note address."""
        note_id = f"https://example.com/notes/{uuid.uuid4()}"
        payload = {
            "id": f"https://example.com/activity/{uuid.uuid4()}",
            "type": "Create",
            "actor": self.actor.actor_id,
            "object": {
                "id": note_id,
                "type": "Note",
                "attributedTo": self.actor.actor_id,
                "content": content,
                "tag": [tag] if tag else [],
            },
        }
        FediActivity.objects.create(
            actor=self.actor,
            ap_id=payload["id"],
            type="Create",
            payload=payload,
            visibility="public",
        )
        return note_id

    def own_answer(self, answered, content="<p>OUI !</p>", named=PEER, handle="@bob@peer.example"):
        """Store an answer written here, addressed the way an answer is."""
        note_id = f"https://example.com/notes/{uuid.uuid4()}"
        payload = {
            "id": f"https://example.com/activity/{uuid.uuid4()}",
            "type": "Create",
            "actor": self.actor.actor_id,
            "object": {
                "id": note_id,
                "type": "Note",
                "attributedTo": self.actor.actor_id,
                "inReplyTo": answered,
                "content": content,
                "to": [named],
                "cc": [AS_PUBLIC],
                "tag": [{"type": "Mention", "href": named, "name": handle}],
            },
        }
        FediActivity.objects.create(
            actor=self.actor,
            ap_id=payload["id"],
            type="Create",
            payload=payload,
            visibility="public",
        )
        return note_id

    def feed(self):
        return self.client.get(reverse("subscribed_timeline")).content.decode()

    # --- the line above a reply ----------------------------------------------

    def test_a_post_that_answers_nothing_gets_no_reference(self):
        self.assertEqual(answering([{"id": "https://example.com/notes/1"}], reader=None), {})

    def test_a_page_handed_over_as_it_is_read_is_answered_all_the_same(self):
        """A peer's page passes a generator, and the second walk found it empty."""
        written = self.answer_note(self.own_answer(self.peer_post(tag=gladiator_tag())))

        said = answering((note for note in [written]), reader=self.user)

        self.assertEqual(next(iter(said.values()))["title"], "Gladiator (2000)")

    def test_an_answer_written_here_reaches_the_feed(self):
        """It used to be filtered out, while a peer's answer was not."""
        self.own_answer(self.peer_post())

        self.assertIn("OUI !", self.feed())

    def test_the_card_names_the_peer_and_the_title_it_was_about(self):
        self.own_answer(self.peer_post(tag=gladiator_tag()))

        html = self.feed()

        self.assertIn("activity-answering", html)
        self.assertIn("Bob", html)
        self.assertIn("Gladiator (2000)", html)

    def test_the_reference_opens_the_post_on_this_server(self):
        answered = self.peer_post(tag=gladiator_tag())
        held = FediRemoteActivity.objects.get(object_id=answered)

        reference = answering([self.answer_note(self.own_answer(answered))], reader=None)

        self.assertEqual(
            next(iter(reference.values()))["href"],
            reverse("remote_note", args=[held.id]),
        )

    def test_an_answer_to_one_of_ours_names_its_author_and_its_own_address(self):
        answered = self.own_post("<p>Gladiator</p>", tag=gladiator_tag())

        answer = self.answer_note(self.own_answer(answered))
        said = next(iter(answering([answer], reader=None).values()))

        self.assertEqual(said["author"]["name"], "alice")
        self.assertEqual(said["href"], answered)

    def test_a_post_nobody_here_holds_leaves_the_name_and_the_server(self):
        """All a card can honestly say when the conversation is elsewhere."""
        written = self.own_answer(STRANGER_NOTE, named=STRANGER, handle="@someone@mamot.example")

        said = next(iter(answering([self.answer_note(written)], reader=None).values()))

        self.assertEqual(said["author"]["name"], "someone")
        self.assertEqual(said["title"], "")
        self.assertEqual(said["href"], STRANGER_NOTE)
        self.assertEqual(said["host"], "mamot.example")

    def test_the_card_says_which_server_when_it_can_say_nothing_else(self):
        self.own_answer(STRANGER_NOTE, named=STRANGER, handle="")

        self.assertIn("mamot.example", self.feed())

    def test_an_answer_to_an_answer_names_who_wrote_that_one(self):
        answered = self.peer_post(tag=gladiator_tag())
        under = FediReply.objects.create(
            parent_note_id=answered,
            ap_id="https://mamot.example/notes/said-something",
            author_actor_id=STRANGER,
            author_display_name="Someone",
            author_username="someone",
            author_profile_url=f"{STRANGER}/page",
            content_html="<p>Not for me</p>",
            in_reply_to=answered,
            published="2026-09-01T10:00:00Z",
        )

        answer = self.answer_note(self.own_answer(under.ap_id))
        said = next(iter(answering([answer], reader=self.user).values()))

        self.assertEqual(said["author"]["name"], "Someone")
        # Straight to the words answered, not to the top of the thread.
        self.assertTrue(said["href"].endswith(f"#reply-{under.id}"))
        self.assertEqual(said["title"], "Gladiator (2000)")

    def test_a_card_about_no_title_draws_no_poster(self):
        """The placeholder read as a hole in the card, not as a missing cover."""
        self.own_answer(self.peer_post())

        self.assertNotIn("activity-poster", self.feed())

    def test_an_unlisted_post_of_ours_is_named_only_to_a_signed_in_reader(self):
        """An answer to it may be mirrored on a page anybody, a search engine too, can open."""
        answered = self.own_post("<p>Gladiator</p>", tag=gladiator_tag())
        FediActivity.objects.filter(object_id=answered).update(visibility=UNLISTED)
        answer = self.answer_note(self.own_answer(answered))

        anyone = next(iter(answering([answer], reader=None).values()))
        member = next(iter(answering([answer], reader=self.user).values()))

        self.assertEqual(anyone["title"], "")
        self.assertEqual(anyone["author"]["name"], "alice")
        self.assertEqual(anyone["href"], answered)
        self.assertEqual(member["title"], "Gladiator (2000)")

    def answer_note(self, note_id):
        """Read back the note an answer was stored as."""
        return FediActivity.objects.get(object_id=note_id).payload["object"]


@override_settings(
    ACTIVITYPUB_ENABLED=True,
    ACTIVITYPUB_DOMAIN="https://example.com",
    ROOT_URLCONF="moviebuff.urls",
)
class ChaseAnsweredPostTests(TestCase):
    """Going to get the one post a reply is about, when we do not hold it."""

    @classmethod
    def setUpTestData(cls):
        FediRemoteActor.objects.create(
            id=PEER, username="bob", display_name="Bob", host=PEER_HOST, is_moviebuff=True
        )

    def answer(self, in_reply_to=STRANGER_NOTE):
        return {
            "id": f"https://peer.example/notes/{uuid.uuid4()}",
            "type": "Note",
            "attributedTo": PEER,
            "inReplyTo": in_reply_to,
            "content": "<p>OUI !</p>",
        }

    def test_an_answer_about_a_post_we_lack_sends_somebody_to_get_it(self):
        answer = self.answer()
        with patch("fedi.tasks._queue") as queued:
            chase_answered_note(answer)

        self.assertEqual(queued.call_args.args[1:], (STRANGER_NOTE, 1, answer["id"]))

    def test_nothing_is_fetched_for_a_post_already_here(self):
        FediRemoteActivity.objects.create(
            remote_actor_id=PEER,
            ap_id="https://peer.example/act/held",
            type="Create",
            payload={"type": "Create", "object": {"id": STRANGER_NOTE, "type": "Note"}},
        )

        with patch("fedi.tasks._queue") as queued:
            chase_answered_note(self.answer())

        queued.assert_not_called()

    def test_nothing_is_fetched_for_a_post_of_our_own(self):
        with patch("fedi.tasks._queue") as queued:
            chase_answered_note(self.answer(in_reply_to="https://example.com/notes/1"))

        queued.assert_not_called()

    def test_a_peer_s_answer_arriving_asks_for_what_it_answers(self):
        with patch("fedi.tasks._queue") as queued:
            record_remote_activity(
                PEER,
                {
                    "id": "https://peer.example/act/1",
                    "type": "Create",
                    "actor": PEER,
                    "object": self.answer(),
                },
            )

        self.assertEqual(queued.call_args.args[1:], (STRANGER_NOTE, 1, PEER))

    def test_the_same_post_is_asked_for_once_in_a_while(self):
        with patch("fedi.tasks._queue") as queued:
            chase_answered_note(self.answer())
            chase_answered_note(self.answer())

        queued.assert_called_once()
        with (
            patch("time.time", return_value=time.time() + CHASED_S + 1),
            patch("fedi.tasks._queue") as queued,
        ):
            chase_answered_note(self.answer())

        queued.assert_called_once()

    def test_a_post_asked_for_lately_spends_nothing_of_the_share(self):
        with patch("fedi.tasks._queue") as queued:
            for _ in range(CHASED_PER_SITE + 5):
                chase_answered_note(self.answer())
            chase_answered_note(self.answer_on(1, target_host="mamot.example"))

        self.assertEqual(queued.call_count, 2)

    def answer_on(self, n, *, target_host):
        return self.answer(in_reply_to=f"https://{target_host}/notes/{n}")

    def test_one_senders_notes_set_off_a_share_of_workers(self):
        with patch("fedi.tasks._queue") as queued:
            for n in range(CHASED_PER_SITE + 5):
                chase_answered_note(self.answer_on(n, target_host=f"host{n}.example"))

        self.assertEqual(queued.call_count, CHASED_PER_SITE)

    def test_a_site_s_answers_lose_no_chase_for_what_others_name_on_it(self):
        with patch("fedi.tasks._queue") as queued:
            for n in range(CHASED_PER_SITE):
                chase_answered_note(self.answer_on(n, target_host="a.victim.example"))
            queued.reset_mock()
            honest = {
                **self.answer_on(9000, target_host="victim.example"),
                "id": "https://victim.example/notes/answer",
            }
            chase_answered_note(honest)

        queued.assert_called_once()

    def test_names_below_one_site_answer_from_one_share(self):
        with patch("fedi.tasks._queue") as queued:
            for n in range(CHASED_PER_SITE + 5):
                note = self.answer_on(n, target_host="elsewhere.example")
                note["id"] = f"https://a{n}.sender.example/notes/1"
                chase_answered_note(note)

        self.assertEqual(queued.call_count, CHASED_PER_SITE)

    def test_a_note_says_who_named_the_post_when_its_id_does_not(self):
        with patch("fedi.tasks._queue") as queued:
            for n in range(CHASED_PER_SITE + 5):
                note = self.answer_on(n, target_host="elsewhere.example")
                del note["id"]
                chase_answered_note(note, named_from=PEER)

        self.assertEqual(queued.call_count, CHASED_PER_SITE)

    def test_past_the_share_a_post_can_be_asked_for_later(self):
        with patch("fedi.tasks._queue"):
            for n in range(CHASED_PER_SITE):
                chase_answered_note(self.answer_on(n, target_host="other.example"))
        late = self.answer_on(0, target_host="another.example")
        with patch("fedi.tasks._queue") as queued:
            chase_answered_note(late)
        queued.assert_not_called()

        with (
            patch("time.time", return_value=time.time() + CHASED_S),
            patch("fedi.tasks._queue") as queued,
        ):
            chase_answered_note(late)

        queued.assert_called_once()

    def test_an_address_with_no_reading_is_no_failure(self):
        note = self.answer(in_reply_to="https://[")
        with patch("fedi.tasks._queue"):
            chase_answered_note(note)

    def test_a_read_past_the_budget_dials_nothing_and_keeps_nothing(self):
        host = urlparse(STRANGER_NOTE).hostname
        while NAMED_BUDGET.consume(host)[0]:
            pass

        with resolving_publicly(), patch("fedi.utils.dialling.get") as dial:
            self.assertFalse(absorb_answered_note(STRANGER_NOTE, 1, "https://peer.example/notes/1"))

        dial.assert_not_called()
        self.assertFalse(FediRemoteActivity.objects.filter(object_id=STRANGER_NOTE).exists())

    def test_a_server_that_fails_leaves_the_next_post_of_its_unasked_for_a_while(self):
        answer = streamed_answer(b"{}")
        answer.status_code = 503
        with resolving_publicly(), patch("fedi.utils.dialling.get", return_value=answer) as dial:
            self.assertFalse(absorb_answered_note(STRANGER_NOTE))
            self.assertFalse(absorb_answered_note(f"{STRANGER_NOTE}-2"))

        dial.assert_called_once()

    # --- keeping what came back ----------------------------------------------

    def stranger_note(self, attributed=STRANGER):
        return {
            "id": STRANGER_NOTE,
            "type": "Note",
            "attributedTo": attributed,
            "content": "<p>Gladiator was worth it</p>",
            "tag": [gladiator_tag()],
        }

    def stranger_actor(self):
        return {
            "id": STRANGER,
            "preferredUsername": "someone",
            "name": "Someone",
            "url": f"{STRANGER}/page",
        }

    def absorb(self, document, actor=None, height=1):
        with (
            patch("fedi.answers.fetch_ap_object", return_value=document),
            patch("fedi.answers.fetch_actor", return_value=actor or self.stranger_actor()),
        ):
            return absorb_answered_note(STRANGER_NOTE, height)

    def test_the_post_comes_back_and_is_kept_under_whoever_wrote_it(self):
        self.assertTrue(self.absorb(self.stranger_note()))

        held = FediRemoteActivity.objects.get(object_id=STRANGER_NOTE)
        self.assertEqual(held.remote_actor_id, STRANGER)
        self.assertEqual(held.payload["object"]["tag"][0]["name"], "Gladiator (2000)")

    def test_a_post_wrapped_in_the_activity_that_published_it_is_read_too(self):
        wrapped = {"id": "https://mamot.example/act/1", "type": "Create"}
        wrapped["object"] = self.stranger_note()

        self.assertTrue(self.absorb(wrapped))
        self.assertTrue(FediRemoteActivity.objects.filter(object_id=STRANGER_NOTE).exists())

    def test_a_post_claiming_an_author_on_another_server_is_refused(self):
        """A post is published by the server that serves it, and by no other."""
        self.assertFalse(self.absorb(self.stranger_note(attributed=PEER)))
        self.assertFalse(FediRemoteActivity.objects.filter(object_id=STRANGER_NOTE).exists())

    def test_a_document_that_is_not_the_post_asked_for_is_refused(self):
        elsewhere = {**self.stranger_note(), "id": "https://mamot.example/notes/other"}

        self.assertFalse(self.absorb(elsewhere))
        self.assertFalse(FediRemoteActivity.objects.filter(object_id=STRANGER_NOTE).exists())

    def test_a_server_that_says_nothing_leaves_the_card_as_it_was(self):
        self.assertFalse(self.absorb(None))

    def test_a_post_about_a_film_ends_the_walk_up_its_thread(self):
        """What the conversation is about is known: nothing above it is needed."""
        answered_answer = {**self.stranger_note(), "inReplyTo": "https://mamot.example/notes/top"}

        with patch("fedi.tasks._queue") as queued:
            self.absorb(answered_answer)

        queued.assert_not_called()

    def test_a_post_about_nothing_sends_somebody_after_the_one_it_answers(self):
        """The film a conversation is about is at its top, and that is further up."""
        top = "https://mamot.example/notes/top"
        chatter = {**self.stranger_note(), "tag": [], "inReplyTo": top}

        with patch("fedi.tasks._queue") as queued:
            self.absorb(chatter)

        self.assertEqual(queued.call_args.args[1:], (top, 2, STRANGER_NOTE))

    def test_the_walk_up_a_thread_stops_at_its_bound(self):
        """Past that it is somebody else's server paying for a thread of any depth."""
        chatter = {**self.stranger_note(), "tag": [], "inReplyTo": "https://mamot.example/notes/1"}

        with patch("fedi.tasks._queue") as queued:
            self.absorb(chatter, height=ANCESTORS_MAX)

        queued.assert_not_called()
        self.assertTrue(FediRemoteActivity.objects.filter(object_id=STRANGER_NOTE).exists())


@override_settings(
    ACTIVITYPUB_ENABLED=True,
    ACTIVITYPUB_DOMAIN="https://example.com",
    ROOT_URLCONF="moviebuff.urls",
)
class AnswerUnderItsPostTests(TestCase):
    """A followed account's answer, under the post it answers as well as in the feed."""

    @classmethod
    def setUpTestData(cls):
        cls.user = get_user_model().objects.create_user(username="alice", password="pwd")
        profile = cls.user.userprofile
        profile.fedi_enabled = True
        profile.save()
        cls.actor = cls.user.fediactor
        cls.peer = FediRemoteActor.objects.create(
            id=PEER,
            username="bob",
            display_name="Bob",
            host=PEER_HOST,
            profile_url=f"{PEER}/page",
            is_moviebuff=True,
        )
        FediFollowing.objects.create(
            actor=cls.actor, remote_actor_id=PEER, state=FediFollowing.ACCEPTED
        )

    def setUp(self):
        self.client.force_login(self.user)

    def stranger_post(self):
        """A post by somebody nobody follows, held here as context."""
        FediRemoteActor.objects.create(
            id=STRANGER, username="someone", display_name="Someone", host="mamot.example"
        )
        FediRemoteActivity.objects.create(
            remote_actor_id=STRANGER,
            ap_id="https://mamot.example/act/1",
            type="Create",
            payload={
                "type": "Create",
                "actor": STRANGER,
                "object": {
                    "id": STRANGER_NOTE,
                    "type": "Note",
                    "attributedTo": STRANGER,
                    "to": ["https://www.w3.org/ns/activitystreams#Public"],
                    "content": "<p>Gladiator was worth it</p>",
                    "tag": [gladiator_tag()],
                },
            },
        )
        return STRANGER_NOTE

    def peer_answers(self, answered, content="<p>OUI !</p>"):
        record_remote_activity(
            PEER,
            {
                "id": f"https://peer.example/act/{uuid.uuid4()}",
                "type": "Create",
                "actor": PEER,
                "object": {
                    "id": f"https://peer.example/notes/{uuid.uuid4()}",
                    "type": "Note",
                    "attributedTo": PEER,
                    "to": ["https://www.w3.org/ns/activitystreams#Public"],
                    "inReplyTo": answered,
                    "content": content,
                },
            },
        )

    def test_the_post_it_answers_has_it_in_its_thread(self):
        """The page said nobody had answered while the answer sat two tables away."""
        answered = self.stranger_post()

        self.peer_answers(answered)

        reply = FediReply.objects.get(parent_note_id=answered)
        self.assertEqual(reply.author_username, "bob")
        self.assertEqual(reply.depth, 1)
        self.assertIn("OUI !", reply.content_html)

    def test_the_page_of_that_post_reads_the_answer(self):
        answered = self.stranger_post()
        self.peer_answers(answered)
        held = FediRemoteActivity.objects.get(object_id=answered)

        page = self.client.get(reverse("remote_note", args=[held.id])).content.decode()

        self.assertIn("OUI !", page)
        self.assertIn("Bob", page)

    def test_an_answer_to_a_conversation_we_hold_no_part_of_is_left_alone(self):
        self.peer_answers("https://elsewhere.example/notes/never-seen")

        self.assertFalse(FediReply.objects.exists())

    def test_the_same_outbox_read_twice_files_one_answer(self):
        answered = self.stranger_post()
        note = {
            "id": "https://peer.example/notes/said-it",
            "type": "Note",
            "attributedTo": PEER,
            "inReplyTo": answered,
            "content": "<p>OUI !</p>",
        }
        for _ in range(2):
            record_remote_activity(
                PEER,
                {
                    "id": "https://peer.example/act/1",
                    "type": "Create",
                    "actor": PEER,
                    "object": note,
                },
            )

        self.assertEqual(FediReply.objects.count(), 1)

    def test_an_answer_naming_another_accounts_answer_leaves_it_as_it_was(self):
        answered = self.stranger_post()
        self.peer_answers(answered)
        carol = "https://peer.example/users/carol"
        theirs = FediReply.objects.get()
        theirs.author_actor_id = carol
        theirs.save()

        record_remote_activity(
            PEER,
            {
                "id": "https://peer.example/act/taken",
                "type": "Create",
                "actor": PEER,
                "object": {
                    "id": theirs.ap_id,
                    "type": "Note",
                    "attributedTo": PEER,
                    "inReplyTo": answered,
                    "content": "<p>mine now</p>",
                },
            },
        )

        theirs.refresh_from_db()
        self.assertEqual(theirs.author_actor_id, carol)
        self.assertIn("OUI !", theirs.content_html)

    def test_nobody_is_told_about_a_conversation_that_is_not_theirs(self):
        from notifications.models import Notification

        self.peer_answers(self.stranger_post())

        self.assertFalse(Notification.objects.exists())

    def test_an_answer_drawn_as_a_card_is_not_also_read_under_the_post(self):
        """Both are on the same screenful, and the words were met twice."""
        answered = self.stranger_post()
        self.peer_answers(answered)

        html = self.client.get(reverse("network_timeline")).content.decode()

        self.assertEqual(html.count("OUI !"), 1)


@override_settings(
    ACTIVITYPUB_ENABLED=True,
    ACTIVITYPUB_DOMAIN="https://example.com",
    ROOT_URLCONF="moviebuff.urls",
)
class PeerPagesAreReadHereTests(TestCase):
    """A peer's account, their answers, and the way into a post — all on this server."""

    @classmethod
    def setUpTestData(cls):
        cls.user = get_user_model().objects.create_user(username="alice", password="pwd")
        profile = cls.user.userprofile
        profile.fedi_enabled = True
        profile.save()
        cls.actor = cls.user.fediactor
        cls.peer = FediRemoteActor.objects.create(
            id=PEER,
            username="bob",
            display_name="Bob",
            host=PEER_HOST,
            profile_url=f"{PEER}/page",
            is_moviebuff=True,
        )
        FediFollowing.objects.create(
            actor=cls.actor, remote_actor_id=PEER, state=FediFollowing.ACCEPTED
        )
        cls.post = FediRemoteActivity.objects.create(
            remote_actor_id=PEER,
            ap_id=f"https://peer.example/act/{uuid.uuid4()}",
            type="Create",
            payload={
                "type": "Create",
                "actor": PEER,
                "object": {
                    "id": "https://peer.example/notes/a-post",
                    "type": "Note",
                    "attributedTo": PEER,
                    "content": "<p>Gladiator was worth it</p>",
                    "tag": [gladiator_tag()],
                },
            },
        )

    def setUp(self):
        self.client.force_login(self.user)

    def peer_answer(self):
        """An answer of the peer's, under a post this server holds."""
        return FediReply.objects.create(
            parent_note_id="https://peer.example/notes/a-post",
            ap_id="https://peer.example/notes/an-answer",
            author_actor_id=PEER,
            author_display_name="Bob",
            author_username="bob",
            # What their own server says, which is not where a reader goes.
            author_profile_url=f"{PEER}/page",
            content_html="<p>and the sequel too</p>",
            in_reply_to="https://peer.example/notes/a-post",
            published="2026-09-01T10:00:00Z",
            raw={
                "id": "https://peer.example/notes/an-answer",
                "type": "Note",
                "attributedTo": PEER,
                "inReplyTo": "https://peer.example/notes/a-post",
                "content": "<p>and the sequel too</p>",
            },
        )

    def post_page(self):
        return self.client.get(reverse("remote_note", args=[self.post.id])).content.decode()

    def peer_page(self):
        return self.client.get(reverse("remote_profile", args=[PEER_HOST, "bob"])).content.decode()

    def test_a_thread_names_its_author_with_their_page_on_this_server(self):
        self.peer_answer()

        html = self.post_page()

        self.assertIn(reverse("remote_profile", args=[PEER_HOST, "bob"]), html)
        self.assertNotIn(f'href="{PEER}/page"', html)

    def test_an_author_this_server_has_never_held_still_gets_a_page_here(self):
        """The page goes and finds them; one address serves known and unknown."""
        FediReply.objects.create(
            parent_note_id="https://peer.example/notes/a-post",
            ap_id="https://mamot.example/notes/said-so",
            author_actor_id=STRANGER,
            author_username="someone",
            author_profile_url=f"{STRANGER}/page",
            content_html="<p>no</p>",
            in_reply_to="https://peer.example/notes/a-post",
            published="2026-09-01T11:00:00Z",
        )

        html = self.post_page()

        self.assertIn(reverse("remote_profile", args=["mamot.example", "someone"]), html)

    def test_an_answer_of_ours_keeps_the_page_it_was_stored_with(self):
        FediReply.objects.create(
            parent_note_id="https://peer.example/notes/a-post",
            ap_id="https://example.com/notes/mine",
            author_actor_id=self.actor.actor_id,
            author_username="alice",
            author_profile_url=reverse("actor", args=["alice"]),
            content_html="<p>agreed</p>",
            in_reply_to="https://peer.example/notes/a-post",
            published="2026-09-01T12:00:00Z",
        )

        self.assertIn(reverse("actor", args=["alice"]), self.post_page())

    def test_the_page_of_an_account_holds_the_answers_it_wrote(self):
        """They were readable only by whoever thought to open the right post."""
        self.peer_answer()

        html = self.peer_page()

        self.assertIn("and the sequel too", html)
        self.assertIn("activity-answering", html)

    def test_an_answer_on_that_page_is_read_where_it_was_said(self):
        answer = self.peer_answer()

        html = self.peer_page()

        self.assertIn(f"{reverse('remote_note', args=[self.post.id])}#reply-{answer.id}", html)

    def test_a_shelf_tab_holds_entries_and_not_answers(self):
        self.peer_answer()

        html = self.client.get(
            reverse("remote_profile", args=[PEER_HOST, "bob"]), {"tab": "watchlist"}
        ).content.decode()

        self.assertNotIn("and the sequel too", html)

    def test_the_moment_on_a_card_opens_the_post(self):
        """It names one post and nothing else, and was three taps deep in a menu."""
        html = self.peer_page()

        self.assertIn("moment-link", html)
        self.assertIn(f'href="{reverse("remote_note", args=[self.post.id])}"', html)

    def test_the_moment_on_the_post_s_own_page_opens_nothing(self):
        self.assertNotIn("moment-link", self.post_page())
