"""The widest of the three feeds: this server, and every one it has heard from."""

import uuid

from django.contrib.auth import get_user_model
from django.test import TestCase, override_settings
from django.urls import reverse
from django.utils import timezone

from fedi.models import (
    FediActivity,
    FediBoost,
    FediFollowing,
    FediRemoteActivity,
    FediRemoteActor,
    FediReply,
)
from users.models import UserProfile

PEER = "https://peer.example/actors/bob"
STRANGER = "https://third.example/actors/carol"
PUBLIC = "https://www.w3.org/ns/activitystreams#Public"


def gladiator():
    return [{"type": "Movie", "name": "Gladiator (2000)", "href": "https://example.com/movies/1"}]


@override_settings(
    ACTIVITYPUB_ENABLED=True,
    ACTIVITYPUB_DOMAIN="https://example.com",
    ROOT_URLCONF="moviebuff.urls",
)
class NetworkTimelineTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        User = get_user_model()
        cls.user = User.objects.create_user(username="alice", password="pwd")
        profile = cls.user.userprofile
        profile.fedi_enabled = True
        profile.save()
        cls.actor = cls.user.fediactor
        cls.other = User.objects.create_user(username="bob", password="pwd")
        other_profile = cls.other.userprofile
        other_profile.fedi_enabled = True
        other_profile.save()
        cls.other_actor = cls.other.fediactor
        cls.peer = FediRemoteActor.objects.create(
            id=PEER,
            username="bob",
            display_name="Bob",
            host="peer.example",
            is_moviebuff=True,
        )
        cls.stranger = FediRemoteActor.objects.create(
            id=STRANGER,
            username="carol",
            display_name="Carol",
            host="third.example",
            is_moviebuff=True,
        )
        FediFollowing.objects.create(
            actor=cls.actor, remote_actor_id=PEER, state=FediFollowing.ACCEPTED
        )

    def setUp(self):
        self.client.force_login(self.user)

    def write(
        self,
        actor,
        content,
        *,
        visibility="public",
        backfilled=False,
        in_reply_to=None,
        titled=True,
        extra=None,
    ):
        note_id = f"https://example.com/notes/{uuid.uuid4()}"
        payload = {
            "id": f"https://example.com/activity/{uuid.uuid4()}",
            "type": "Create",
            "actor": actor.actor_id,
            "object": {
                "id": note_id,
                "type": "Note",
                "content": content,
                **(extra or {}),
            },
        }
        if titled:
            payload["object"]["tag"] = gladiator()
        if in_reply_to:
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

    def arrives_from(self, remote_actor, content, *, titled=True, in_reply_to=None, extra=None):
        note_id = f"https://{remote_actor.host}/notes/{uuid.uuid4()}"
        activity_id = f"https://{remote_actor.host}/act/{uuid.uuid4()}"
        note = {
            "id": note_id,
            "type": "Note",
            "content": content,
            "attributedTo": remote_actor.id,
            "to": [PUBLIC],
            **(extra or {}),
        }
        if titled:
            note["tag"] = gladiator()
        if in_reply_to:
            note["inReplyTo"] = in_reply_to
        activity = FediRemoteActivity.objects.create(
            remote_actor=remote_actor,
            ap_id=activity_id,
            type="Create",
            object_id=note_id,
            payload={
                "id": activity_id,
                "type": "Create",
                "actor": remote_actor.id,
                "object": note,
            },
        )
        return activity, note_id

    def feed(self):
        return self.client.get(reverse("network_timeline")).content.decode()

    @staticmethod
    def card(note_id):
        """What a post on the page is found by: a card about a film prints its title."""
        return f'data-item-key="{note_id}"'

    def test_what_was_written_here_is_in_it(self):
        note_id = self.write(self.other_actor, "watched by somebody here")

        self.assertIn(self.card(note_id), self.feed())

    def test_the_reader_s_own_posts_are_in_it_without_asking(self):
        note_id = self.write(self.actor, "watched by the reader")

        self.assertIn(self.card(note_id), self.feed())

    def test_a_followed_account_elsewhere_is_in_it(self):
        _, note_id = self.arrives_from(self.peer, "watched on a server we follow")

        self.assertIn(self.card(note_id), self.feed())

    def test_a_server_nobody_here_follows_is_in_it_too(self):
        _, note_id = self.arrives_from(self.stranger, "watched by a stranger")

        html = self.feed()

        self.assertIn(self.card(note_id), html)
        self.assertNotIn(
            self.card(note_id), self.client.get(reverse("local_timeline")).content.decode()
        )
        self.assertNotIn(
            self.card(note_id),
            self.client.get(reverse("subscribed_timeline")).content.decode(),
        )

    def test_a_post_that_was_passed_on_is_on_the_page_once(self):
        activity, note_id = self.arrives_from(self.stranger, "passed along")
        FediBoost.objects.create(
            ap_id=f"https://peer.example/act/{uuid.uuid4()}",
            booster=self.peer,
            activity=activity,
        )

        self.assertEqual(self.feed().count(self.card(note_id)), 1)

    def test_a_post_addressed_to_followers_stays_off_it(self):
        self.write(self.other_actor, "said to followers only", visibility="followers")

        self.assertNotIn("said to followers only", self.feed())

    def test_an_imported_history_stays_out(self):
        self.write(self.other_actor, "watched years ago", backfilled=True)

        self.assertNotIn("watched years ago", self.feed())

    def test_an_answer_is_read_with_the_post_it_answers_named_above_it(self):
        _, note_id = self.arrives_from(self.peer, "watched on a server we follow")
        self.write(self.actor, "my answer to them", in_reply_to=note_id)

        html = self.feed()
        self.assertIn("my answer to them", html)
        self.assertIn("activity-answering", html)

    def test_a_post_about_nothing_stays_off_it_and_in_the_feed_of_who_follows_if_they_ask(self):
        self.arrives_from(self.peer, "italian, english, a bit of romanian", titled=False)
        UserProfile.objects.filter(user=self.user).update(feed_shows_other_topics=True)

        self.assertNotIn("a bit of romanian", self.feed())
        self.assertIn(
            "a bit of romanian",
            self.client.get(reverse("subscribed_timeline")).content.decode(),
        )

    def test_an_older_note_naming_its_film_only_in_its_extension_is_in_it(self):
        self.arrives_from(
            self.peer, "watched the old way", titled=False, extra={"movie": {"tmdb_id": 98}}
        )

        self.assertIn("watched the old way", self.feed())

    def test_a_recap_here_or_from_a_peer_is_in_it_with_its_answers(self):
        self.write(
            self.other_actor,
            "my year",
            titled=False,
            extra={"recap": {"year": 2025, "href": "https://example.com/recap/k/"}},
        )
        _, theirs = self.arrives_from(
            self.stranger,
            "their year",
            titled=False,
            extra={"recap": {"year": 2025, "href": "https://third.example/recap/k/"}},
        )
        self.arrives_from(self.peer, "what a year", titled=False, in_reply_to=theirs)

        html = self.feed()
        for said in ("my year", "their year", "what a year"):
            with self.subTest(said=said):
                self.assertIn(said, html)

    def test_an_answer_under_a_post_about_a_film_is_in_it(self):
        _, film = self.arrives_from(self.stranger, "Gladiator was worth it")
        self.arrives_from(self.peer, "OUI !", titled=False, in_reply_to=film)

        self.assertIn("OUI !", self.feed())

    def test_an_answer_that_came_before_its_post_is_in_it_once_the_post_is(self):
        film = f"https://third.example/notes/{uuid.uuid4()}"
        self.arrives_from(self.peer, "OUI !", titled=False, in_reply_to=film)
        self.assertNotIn("OUI !", self.feed())

        FediRemoteActivity.objects.create(
            remote_actor=self.stranger,
            ap_id=f"https://third.example/act/{uuid.uuid4()}",
            type="Create",
            payload={
                "type": "Create",
                "object": {"id": film, "type": "Note", "content": "a film", "tag": gladiator()},
            },
        )

        self.assertIn("OUI !", self.feed())

    def test_an_answer_far_down_a_conversation_about_a_film_is_in_it(self):
        _, film = self.arrives_from(self.stranger, "Gladiator was worth it")
        _, aside = self.arrives_from(self.stranger, "was it though", titled=False, in_reply_to=film)
        self.arrives_from(self.peer, "it was", titled=False, in_reply_to=aside)

        html = self.feed()
        self.assertIn("was it though", html)
        self.assertIn("it was", html)

    def test_an_answer_to_a_line_in_a_thread_about_a_film_is_in_it(self):
        _, film = self.arrives_from(self.stranger, "Gladiator was worth it")
        line = "https://fourth.example/notes/line"
        FediReply.objects.create(
            parent_note_id=film,
            ap_id=line,
            author_actor_id="https://fourth.example/users/dan",
            published=timezone.now(),
        )
        self.arrives_from(self.peer, "agreed with dan", titled=False, in_reply_to=line)

        self.assertIn("agreed with dan", self.feed())

    def test_an_answer_in_a_conversation_about_nothing_stays_off_it(self):
        _, chatter = self.arrives_from(self.peer, "how many languages", titled=False)
        self.write(self.actor, "three of them", in_reply_to=chatter, titled=False)

        self.assertNotIn("three of them", self.feed())
        self.assertIn("three of them", self.client.get(reverse("local_timeline")).content.decode())

    def test_the_page_offers_the_three_ways_of_reading_it(self):
        html = self.feed()

        for url in (
            reverse("subscribed_timeline"),
            reverse("local_timeline"),
            reverse("network_timeline"),
        ):
            self.assertIn(f'href="{url}"', html)
        self.assertIn('aria-current="page"', html)

    def test_a_guest_reads_it_too(self):
        note_id = self.write(self.other_actor, "watched by somebody here")
        _, remote_id = self.arrives_from(self.stranger, "watched by a stranger")
        self.client.logout()

        html = self.feed()

        self.assertIn(self.card(note_id), html)
        self.assertIn(self.card(remote_id), html)

    def test_a_guest_is_offered_the_two_feeds_a_guest_can_read(self):
        self.client.logout()

        html = self.feed()

        self.assertIn(f'href="{reverse("local_timeline")}"', html)
        self.assertIn(f'href="{reverse("network_timeline")}"', html)
        self.assertNotIn(f'href="{reverse("subscribed_timeline")}"', html)

    def test_a_post_for_its_author_s_followers_stays_off_it(self):
        _, note_id = self.arrives_from(
            self.peer, "for my followers", extra={"to": [f"{PEER}/followers"]}
        )

        self.assertNotIn(self.card(note_id), self.feed())

    def test_a_post_its_author_kept_off_the_timelines_stays_off_it(self):
        _, note_id = self.arrives_from(
            self.peer,
            "unlisted",
            extra={"to": [f"{PEER}/followers"], "cc": [PUBLIC]},
        )

        self.assertNotIn(self.card(note_id), self.feed())

    def test_the_audience_may_be_named_on_the_activity_alone(self):
        activity, note_id = self.arrives_from(self.peer, "addressed outside", extra={"to": []})
        activity.payload["to"] = [PUBLIC]
        activity.save(update_fields=["payload"])

        self.assertIn(self.card(note_id), self.feed())

    def test_the_feed_says_when_it_holds_nothing(self):
        self.assertIn("Nothing has been posted yet.", self.feed())
