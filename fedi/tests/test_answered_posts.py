"""What a card says above a reply, and how it gets what it needs to say it.

Three cases, and a card for each: the post is one of ours, the post is a peer's
that we hold, and the post is one this server has never seen — which is the
common one, since following somebody is not following everybody they talk to.
"""

import uuid

from django.contrib.auth import get_user_model
from django.test import TestCase, override_settings
from django.urls import reverse

from fedi.answers import answering
from fedi.models import (
    FediActivity,
    FediFollowing,
    FediRemoteActivity,
    FediRemoteActor,
    FediReply,
)
from fedi.services.remote_sync import record_remote_activity
from fedi.utils import AS_PUBLIC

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
    def setUp(self):
        self.user = get_user_model().objects.create_user(username="alice", password="pwd")
        profile = self.user.userprofile
        profile.fedi_enabled = True
        # Nobody follows themselves, and it is the reader's own answers this
        # feed has to be able to show.
        profile.feed_shows_own_posts = True
        profile.save()
        self.actor = self.user.fediactor
        FediRemoteActor.objects.create(
            id=PEER,
            username="bob",
            display_name="Bob",
            host=PEER_HOST,
            is_moviebuff=True,
        )
        FediFollowing.objects.create(
            actor=self.actor, remote_actor_id=PEER, state=FediFollowing.ACCEPTED
        )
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
        self.assertEqual(answering([{"id": "https://example.com/notes/1"}]), {})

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

        reference = answering([self.answer_note(self.own_answer(answered))])

        self.assertEqual(
            next(iter(reference.values()))["href"],
            reverse("remote_note", args=[held.id]),
        )

    def test_an_answer_to_one_of_ours_names_its_author_and_its_own_address(self):
        answered = self.own_post("<p>Gladiator</p>", tag=gladiator_tag())

        said = next(iter(answering([self.answer_note(self.own_answer(answered))]).values()))

        self.assertEqual(said["author"]["name"], "alice")
        self.assertEqual(said["href"], answered)

    def test_a_post_nobody_here_holds_leaves_the_name_and_the_server(self):
        """All a card can honestly say when the conversation is elsewhere."""
        written = self.own_answer(STRANGER_NOTE, named=STRANGER, handle="@someone@mamot.example")

        said = next(iter(answering([self.answer_note(written)]).values()))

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

        said = next(iter(answering([self.answer_note(self.own_answer(under.ap_id))]).values()))

        self.assertEqual(said["author"]["name"], "Someone")
        # Straight to the words answered, not to the top of the thread.
        self.assertTrue(said["href"].endswith(f"#reply-{under.id}"))
        self.assertEqual(said["title"], "Gladiator (2000)")

    def test_a_card_about_no_title_draws_no_poster(self):
        """The placeholder read as a hole in the card, not as a missing cover."""
        self.own_answer(self.peer_post())

        self.assertNotIn("activity-poster", self.feed())

    def answer_note(self, note_id):
        """Read back the note an answer was stored as."""
        return FediActivity.objects.get(object_id=note_id).payload["object"]
