"""The widest of the three feeds: this server, and every one it has heard from.

Where the feed of accounts you follow is a choice and this server's feed is a
place, this one is everything the server actually holds — its own posts, the
reader's included, and every post any other server has sent it, whether or not
anybody here follows whoever wrote it. What it cannot hold is the rest of the
Fediverse: nothing walks out to fetch a stranger's post while a page is drawn,
so the limit of the feed is the limit of what has arrived.
"""

import uuid

from django.contrib.auth import get_user_model
from django.test import TestCase, override_settings
from django.urls import reverse

from fedi.models import (
    FediActivity,
    FediBoost,
    FediFollowing,
    FediRemoteActivity,
    FediRemoteActor,
)

PEER = "https://peer.example/actors/bob"
STRANGER = "https://third.example/actors/carol"


@override_settings(
    ACTIVITYPUB_ENABLED=True,
    ACTIVITYPUB_DOMAIN="https://example.com",
    ROOT_URLCONF="moviebuff.urls",
)
class NetworkTimelineTests(TestCase):
    def setUp(self):
        User = get_user_model()
        self.user = User.objects.create_user(username="alice", password="pwd")
        profile = self.user.userprofile
        profile.fedi_enabled = True
        profile.save()
        self.actor = self.user.fediactor
        self.other = User.objects.create_user(username="bob", password="pwd")
        other_profile = self.other.userprofile
        other_profile.fedi_enabled = True
        other_profile.save()
        self.other_actor = self.other.fediactor
        self.peer = FediRemoteActor.objects.create(
            id=PEER,
            username="bob",
            display_name="Bob",
            host="peer.example",
            is_moviebuff=True,
        )
        # A server nobody here follows. Its posts are on this server all the
        # same: one of them was passed on by somebody who is followed.
        self.stranger = FediRemoteActor.objects.create(
            id=STRANGER,
            username="carol",
            display_name="Carol",
            host="third.example",
            is_moviebuff=True,
        )
        FediFollowing.objects.create(
            actor=self.actor, remote_actor_id=PEER, state=FediFollowing.ACCEPTED
        )
        self.client.force_login(self.user)

    def write(self, actor, content, *, visibility="public", backfilled=False, in_reply_to=None):
        note_id = f"https://example.com/notes/{uuid.uuid4()}"
        payload = {
            "id": f"https://example.com/activity/{uuid.uuid4()}",
            "type": "Create",
            "actor": actor.actor_id,
            "object": {
                "id": note_id,
                "type": "Note",
                "content": content,
            },
        }
        if in_reply_to:
            # Written only when there is one: a payload carrying the key with
            # nothing in it is not a post that answers nothing, and the feed
            # reads it as an answer whose parent it cannot find.
            payload["object"]["inReplyTo"] = in_reply_to
        FediActivity.objects.create(
            actor=actor,
            ap_id=payload["id"],
            type="Create",
            payload=payload,
            visibility=visibility,
            backfilled=backfilled,
        )
        return note_id

    def arrives_from(self, remote_actor, content):
        note_id = f"https://{remote_actor.host}/notes/{uuid.uuid4()}"
        activity_id = f"https://{remote_actor.host}/act/{uuid.uuid4()}"
        activity = FediRemoteActivity.objects.create(
            remote_actor=remote_actor,
            ap_id=activity_id,
            type="Create",
            object_id=note_id,
            payload={
                "id": activity_id,
                "type": "Create",
                "actor": remote_actor.id,
                "object": {
                    "id": note_id,
                    "type": "Note",
                    "content": content,
                    "attributedTo": remote_actor.id,
                },
            },
        )
        return activity, note_id

    def feed(self):
        return self.client.get(reverse("network_timeline")).content.decode()

    def test_what_was_written_here_is_in_it(self):
        self.write(self.other_actor, "watched by somebody here")

        self.assertIn("watched by somebody here", self.feed())

    def test_the_reader_s_own_posts_are_in_it_without_asking(self):
        """No switch on this tab: a feed of every server holds this one whole."""
        self.write(self.actor, "watched by the reader")

        self.assertIn("watched by the reader", self.feed())

    def test_a_followed_account_elsewhere_is_in_it(self):
        self.arrives_from(self.peer, "watched on a server we follow")

        self.assertIn("watched on a server we follow", self.feed())

    def test_a_server_nobody_here_follows_is_in_it_too(self):
        """The one thing this feed does that the other two cannot."""
        self.arrives_from(self.stranger, "watched by a stranger")

        html = self.feed()

        self.assertIn("watched by a stranger", html)
        self.assertNotIn(
            "watched by a stranger", self.client.get(reverse("local_timeline")).content.decode()
        )
        self.assertNotIn(
            "watched by a stranger",
            self.client.get(reverse("subscribed_timeline")).content.decode(),
        )

    def test_a_post_that_was_passed_on_is_on_the_page_once(self):
        """A boost is read for the post it carries, and the post is here already."""
        activity, note_id = self.arrives_from(self.stranger, "passed along")
        FediBoost.objects.create(
            ap_id=f"https://peer.example/act/{uuid.uuid4()}",
            booster=self.peer,
            activity=activity,
        )

        self.assertEqual(self.feed().count(f'data-item-key="{note_id}"'), 1)

    def test_a_post_addressed_to_followers_stays_off_it(self):
        self.write(self.other_actor, "said to followers only", visibility="followers")

        self.assertNotIn("said to followers only", self.feed())

    def test_an_imported_history_stays_out(self):
        """The rule every feed follows: a record is not news."""
        self.write(self.other_actor, "watched years ago", backfilled=True)

        self.assertNotIn("watched years ago", self.feed())

    def test_an_answer_is_read_with_the_post_it_answers_named_above_it(self):
        _, note_id = self.arrives_from(self.peer, "watched on a server we follow")
        self.write(self.actor, "my answer to them", in_reply_to=note_id)

        html = self.feed()
        self.assertIn("my answer to them", html)
        self.assertIn("activity-answering", html)

    def test_the_page_offers_the_three_ways_of_reading_it(self):
        html = self.feed()

        for url in (
            reverse("subscribed_timeline"),
            reverse("local_timeline"),
            reverse("network_timeline"),
        ):
            self.assertIn(f'href="{url}"', html)
        self.assertIn('aria-current="page"', html)

    def test_a_guest_is_asked_to_sign_in(self):
        self.client.logout()

        self.assertRedirects(self.client.get(reverse("network_timeline")), f"{reverse('login')}")

    def test_the_feed_says_when_it_holds_nothing(self):
        self.assertIn("no other server has sent anything", self.feed())
