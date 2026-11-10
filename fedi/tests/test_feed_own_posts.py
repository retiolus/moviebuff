"""What a member wrote, in the feed of the accounts they follow.

Nobody follows themselves, so that feed holds everything except its reader's
own posts. A switch on the page puts them back in, and it is the account that
remembers the answer.
"""

import uuid
from urllib.parse import quote

from django.contrib.auth import get_user_model
from django.test import TestCase, override_settings
from django.urls import reverse

from fedi.models import FediActivity, FediFollowing, FediRemoteActivity, FediRemoteActor
from fedi.services.remote_sync import record_remote_activity

PEER = "https://peer.example/actors/bob"


@override_settings(
    ACTIVITYPUB_ENABLED=True,
    ACTIVITYPUB_DOMAIN="https://example.com",
    ROOT_URLCONF="moviebuff.urls",
)
class FeedOwnPostsTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        cls.user = get_user_model().objects.create_user(username="alice", password="pwd")
        profile = cls.user.userprofile
        profile.fedi_enabled = True
        profile.save()
        cls.actor = cls.user.fediactor
        FediRemoteActor.objects.create(
            id=PEER,
            username="bob",
            display_name="Bob",
            host="peer.example",
            is_moviebuff=True,
        )
        FediFollowing.objects.create(
            actor=cls.actor, remote_actor_id=PEER, state=FediFollowing.ACCEPTED
        )

    def setUp(self):
        self.write("a post of my own")
        self.peer_writes("a post of theirs")
        self.client.force_login(self.user)

    def write(self, content, *, visibility="public", backfilled=False):
        payload = {
            "id": f"https://example.com/activity/{uuid.uuid4()}",
            "type": "Create",
            "actor": self.actor.actor_id,
            "object": {
                "id": f"https://example.com/notes/{uuid.uuid4()}",
                "type": "Note",
                "content": content,
            },
        }
        return FediActivity.objects.create(
            actor=self.actor,
            ap_id=payload["id"],
            type="Create",
            payload=payload,
            visibility=visibility,
            backfilled=backfilled,
        )

    def peer_writes(self, content):
        record_remote_activity(
            PEER,
            {
                "id": f"https://peer.example/act/{uuid.uuid4()}",
                "type": "Create",
                "actor": PEER,
                "object": {
                    "id": f"https://peer.example/notes/{uuid.uuid4()}",
                    "type": "Note",
                    "content": content,
                    "attributedTo": PEER,
                },
            },
        )

    def feed(self):
        return self.client.get(reverse("subscribed_timeline")).content.decode()

    def switch(self, wanted):
        return self.client.post(
            reverse("set_feed_own_posts"),
            {"show_own": "1" if wanted else "0", "next": reverse("subscribed_timeline")},
        )

    def test_the_feed_leaves_out_what_its_reader_wrote(self):
        html = self.feed()

        self.assertNotIn("a post of my own", html)
        self.assertIn("a post of theirs", html)

    def test_the_switch_puts_them_in(self):
        self.switch(True)

        html = self.feed()

        self.assertIn("a post of my own", html)
        self.assertIn("a post of theirs", html)

    def test_the_choice_outlives_the_page_it_was_made_on(self):
        self.switch(True)
        self.client.logout()
        self.client.force_login(self.user)

        self.assertIn("a post of my own", self.feed())

    def test_the_switch_takes_them_back_out(self):
        self.switch(True)
        self.switch(False)

        self.assertNotIn("a post of my own", self.feed())

    def test_the_page_says_which_way_the_switch_is(self):
        self.assertIn('role="switch" aria-checked="false"', self.feed())

        self.switch(True)

        self.assertIn('role="switch" aria-checked="true"', self.feed())

    def test_this_server_is_read_the_same_either_way(self):
        """That feed already holds every post written here, the reader's included."""
        before = self.client.get(reverse("local_timeline")).content.decode()

        self.switch(True)
        after = self.client.get(reverse("local_timeline")).content.decode()

        self.assertIn("a post of my own", before)
        self.assertIn("a post of my own", after)

    def test_the_reader_is_offered_to_report_their_peers_posts_and_not_their_own(self):
        """Their own post can only be refused as a report, so it is not offered."""
        own = self.write("another post of my own")
        theirs = FediRemoteActivity.objects.get(type="Create")

        def reporting(act):
            note_id = act.payload["object"]["id"]
            return f"{reverse('report_account')}?post={quote(note_id, safe='')}"

        self.switch(True)
        for feed in ("subscribed_timeline", "local_timeline"):
            with self.subTest(feed):
                html = self.client.get(reverse(feed)).content.decode()
                self.assertIn("another post of my own", html)
                self.assertNotIn(reporting(own), html)
        self.assertIn(reporting(theirs), self.feed())

    def test_an_imported_history_stays_out_of_the_feed(self):
        """The same rule the rest of the feed follows: a record is not news."""
        self.write("watched years ago", backfilled=True)
        self.switch(True)

        self.assertNotIn("watched years ago", self.feed())

    def test_an_answer_reaches_the_feed_saying_what_it_answers(self):
        """It was held back while a peer's answer was not; both read alike now."""
        remote = FediRemoteActivity.objects.get()
        payload = {
            "id": f"https://example.com/activity/{uuid.uuid4()}",
            "type": "Create",
            "actor": self.actor.actor_id,
            "object": {
                "id": f"https://example.com/notes/{uuid.uuid4()}",
                "type": "Note",
                "content": "my answer to them",
                "inReplyTo": remote.payload["object"]["id"],
            },
        }
        FediActivity.objects.create(
            actor=self.actor, ap_id=payload["id"], type="Create", payload=payload
        )
        self.switch(True)

        html = self.feed()
        self.assertIn("my answer to them", html)
        self.assertIn("activity-answering", html)
