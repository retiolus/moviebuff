"""What a boost looks like in the feed of somebody who follows the booster."""

from unittest.mock import patch

from django.contrib.auth import get_user_model
from django.test import TestCase, override_settings
from django.urls import reverse

from fedi.models import FediBoost, FediFollowing, FediRemoteActor
from fedi.services.boosts import ingest_boost
from fedi.services.remote_sync import record_remote_activity
from fedi.tests.test_boosts import (
    BOB,
    CAROL,
    NOTE,
    announce,
    carol_actor,
    carol_note,
)
from movies.models import Movie


@override_settings(
    ACTIVITYPUB_ENABLED=True,
    ACTIVITYPUB_DOMAIN="https://example.com",
    ROOT_URLCONF="moviebuff.urls",
)
class FeedBoostTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        cls.viewer = get_user_model().objects.create_user(username="alice", password="pwd")
        profile = cls.viewer.userprofile
        profile.fedi_enabled = True
        profile.save()
        cls.actor = cls.viewer.fediactor
        FediRemoteActor.objects.create(
            id=BOB,
            username="bob",
            display_name="Bob",
            host="peer.example",
            is_moviebuff=True,
        )

    def setUp(self):
        self.follow(BOB)
        Movie.objects.create(
            tmdb_id=98,
            imdb_id="tt0172495",
            title="Gladiator",
            overview="A general turned gladiator.",
            release_date="2000-05-01",
            tmdb_poster_path="/poster.jpg",
        )

    def follow(self, actor_id):
        FediFollowing.objects.create(
            actor=self.actor, remote_actor_id=actor_id, state=FediFollowing.ACCEPTED
        )

    def boost(self):
        with (
            patch("fedi.services.boosts.fetch_ap_object", return_value=carol_note()),
            patch("fedi.services.remote_sync.fetch_actor", return_value=carol_actor()),
        ):
            return ingest_boost(announce(), BOB)

    def feed(self):
        self.client.force_login(self.viewer)
        return self.client.get(reverse("subscribed_timeline")).content.decode()

    def test_a_boosted_post_reaches_the_feed_of_whoever_follows_the_booster(self):
        self.boost()

        html = self.feed()

        self.assertIn("Gladiator", html)

    def test_the_card_says_who_passed_it_on(self):
        self.boost()

        html = self.feed()

        self.assertIn("activity-shared", html)
        self.assertIn("Bob", html)

    def test_the_card_is_attributed_to_whoever_wrote_the_post(self):
        self.boost()

        html = self.feed()

        # Carol wrote it; Bob only passed it on. The byline names the author.
        self.assertIn("@carol@third.example", html)

    def test_nothing_is_passed_on_to_somebody_who_follows_nobody(self):
        self.boost()
        other = get_user_model().objects.create_user(username="mallory", password="pwd")
        profile = other.userprofile
        profile.fedi_enabled = True
        profile.save()

        self.client.force_login(other)
        html = self.client.get(reverse("subscribed_timeline")).content.decode()

        self.assertNotIn("Gladiator", html)

    def test_a_reader_who_already_follows_the_author_sees_the_post_once(self):
        self.boost()
        self.follow(CAROL)
        record_remote_activity(
            CAROL,
            {
                "id": "https://third.example/act/1",
                "type": "Create",
                "actor": CAROL,
                "object": carol_note(),
            },
        )

        html = self.feed()

        self.assertEqual(html.count("activity-card"), 1)
        self.assertNotIn("activity-shared", html)

    def test_a_boost_taken_back_leaves_the_feed(self):
        self.boost()
        FediBoost.objects.all().delete()

        self.assertNotIn(NOTE, self.feed())
