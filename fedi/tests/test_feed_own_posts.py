"""What a member wrote, in the feed of the accounts they follow."""

import uuid
from urllib.parse import quote

from django.contrib.auth import get_user_model
from django.test import TestCase, override_settings
from django.urls import reverse

from fedi.models import FediActivity, FediFollowing, FediRemoteActivity, FediRemoteActor
from fedi.services.remote_sync import record_remote_activity

PEER = "https://peer.example/actors/bob"
GLADIATOR = {"type": "Movie", "name": "Gladiator (2000)", "href": "https://peer.example/movies/1"}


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

    def write(self, content, *, visibility="public", backfilled=False, titled=True):
        payload = {
            "id": f"https://example.com/activity/{uuid.uuid4()}",
            "type": "Create",
            "actor": self.actor.actor_id,
            "object": {
                "id": f"https://example.com/notes/{uuid.uuid4()}",
                "type": "Note",
                "content": content,
                "tag": [GLADIATOR] if titled else [],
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

    def peer_writes(self, content, *, titled=True):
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
                    "tag": [GLADIATOR] if titled else [],
                },
            },
        )

    def feed(self):
        return self.client.get(reverse("subscribed_timeline")).content.decode()

    def switch(self, wanted, name="show_own"):
        return self.client.post(
            reverse("set_feed_own_posts"),
            {name: "1" if wanted else "0", "next": reverse("subscribed_timeline")},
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

    def test_the_menu_says_what_the_feed_shows_and_each_choice_posts_its_field(self):
        states = {
            (False, False): "Movies & series",
            (False, True): "Movies & series · My posts",
            (True, False): "Every topic",
            (True, True): "Every topic · My posts",
        }
        for (other, own), label in states.items():
            with self.subTest(other=other, own=own):
                self.switch(other, "show_other_topics")
                self.switch(own)
                html = self.feed()

                self.assertIn(f'<span class="tab-tool-label">{label}</span>', html)
                self.assertIn(f'action="{reverse("set_feed_own_posts")}" method="post"', html)
                for field, value, pressed in (
                    ("show_other_topics", "0", not other),
                    ("show_other_topics", "1", other),
                    ("show_own", "0" if own else "1", own),
                ):
                    self.assertRegex(
                        html,
                        rf'type="submit" class="dropdown-item" name="{field}" value="{value}"'
                        rf'\s+aria-pressed="{str(pressed).lower()}"',
                    )

    def test_the_menu_is_on_the_feed_of_accounts_you_follow_only(self):
        for feed in ("local_timeline", "network_timeline"):
            with self.subTest(feed):
                html = self.client.get(reverse(feed)).content.decode()
                self.assertIn('<div class="tab-tools" id="tab-tools"></div>', html)
                self.assertNotIn(reverse("set_feed_own_posts"), html)

    def test_posts_about_no_title_are_in_only_once_the_reader_asks(self):
        self.switch(True)
        self.write("chatter of my own", titled=False)
        self.peer_writes("chatter of theirs", titled=False)
        chatter = ("chatter of my own", "chatter of theirs")

        before = self.feed()
        self.switch(True, "show_other_topics")
        included = self.feed()
        self.switch(False, "show_other_topics")
        after = self.feed()

        for said in chatter:
            with self.subTest(said):
                self.assertNotIn(said, before)
                self.assertIn(said, included)
                self.assertNotIn(said, after)
        self.assertIn("a post of theirs", before)
        self.assertIn("a post of my own", after)

    def test_this_server_is_read_the_same_either_way(self):
        before = self.client.get(reverse("local_timeline")).content.decode()

        self.switch(True)
        after = self.client.get(reverse("local_timeline")).content.decode()

        self.assertIn("a post of my own", before)
        self.assertIn("a post of my own", after)

    def test_the_reader_is_offered_to_report_their_peers_posts_and_not_their_own(self):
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
        self.write("watched years ago", backfilled=True)
        self.switch(True)

        self.assertNotIn("watched years ago", self.feed())

    def test_an_answer_reaches_the_feed_saying_what_it_answers(self):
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
