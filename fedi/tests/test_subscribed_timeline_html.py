import uuid

from django.contrib.auth import get_user_model
from django.test import TestCase, override_settings
from django.urls import reverse

from fedi.models import (
    FediActivity,
    FediFollowing,
    FediRemoteActivity,
    FediRemoteActor,
)
from movies.models import Movie


@override_settings(
    ACTIVITYPUB_ENABLED=True,
    ACTIVITYPUB_DOMAIN="https://example.com",
    ROOT_URLCONF="moviebuff.urls",
)
class SubscribedTimelineHTMLTests(TestCase):
    def setUp(self):
        User = get_user_model()
        self.user = User.objects.create_user(username="alice", password="pwd")
        profile = self.user.userprofile
        profile.fedi_enabled = True
        profile.save()
        self.actor = self.user.fediactor

        self.movie = Movie.objects.create(
            tmdb_id=1,
            title="The Movie",
            overview="Test",
            release_date="2020-01-01",
            tmdb_poster_path="https://img.example/movie.jpg",
        )

        self._create_local_actor("bob", followed=True, content="hello from bob")
        self._create_local_actor("eve", followed=False, content="hello from eve")

        self._create_remote_actor(
            "https://remote/actors/carol", followed=True, content="hello from carol"
        )
        self._create_remote_actor(
            "https://remote/actors/dave", followed=False, content="hello from dave"
        )

    def _create_local_actor(self, username, followed, content):
        User = get_user_model()
        user = User.objects.create_user(username=username, password="pwd")
        profile = user.userprofile
        profile.fedi_enabled = True
        profile.save()
        actor = user.fediactor
        note_id = f"https://example.com/notes/{uuid.uuid4()}"
        obj = {
            "id": note_id,
            "type": "Note",
            "content": content,
            "url": f"https://example.com/movies/details/{self.movie.id}",
        }
        payload = {
            "@context": ["https://www.w3.org/ns/activitystreams"],
            "id": f"https://example.com/activity/{uuid.uuid4()}",
            "type": "Create",
            "actor": actor.actor_id,
            "object": obj,
        }
        FediActivity.objects.create(actor=actor, ap_id=payload["id"], type="Create", payload=payload)
        if followed:
            FediFollowing.objects.create(
                actor=self.actor,
                remote_actor_id=actor.actor_id,
                state=FediFollowing.ACCEPTED,
            )

    def _create_remote_actor(self, actor_id, followed, content):
        remote_actor = FediRemoteActor.objects.create(
            id=actor_id, username=actor_id.split("/")[-1], host="remote"
        )
        note_id = f"{actor_id}/notes/{uuid.uuid4()}"
        obj = {"id": note_id, "type": "Note", "content": content}
        payload = {
            "@context": ["https://www.w3.org/ns/activitystreams"],
            "id": f"{actor_id}/activity/{uuid.uuid4()}",
            "type": "Create",
            "actor": actor_id,
            "object": obj,
        }
        FediRemoteActivity.objects.create(
            remote_actor=remote_actor, ap_id=payload["id"], type="Create", payload=payload
        )
        if followed:
            FediFollowing.objects.create(
                actor=self.actor,
                remote_actor_id=actor_id,
                state=FediFollowing.ACCEPTED,
            )

    def test_subscribed_timeline_html(self):
        self.client.login(username="alice", password="pwd")
        response = self.client.get("/subscribed")
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, "hello from bob")
        self.assertContains(response, "hello from carol")
        self.assertNotContains(response, "hello from eve")
        self.assertNotContains(response, "hello from dave")
        self.assertContains(response, reverse("remote_profile", args=["remote", "carol"]))

    def test_subscribed_timeline_movie_activity(self):
        remote_actor = FediRemoteActor.objects.create(
            id="https://remote/actors/erin", username="erin", host="remote"
        )
        obj = {
            "id": f"https://remote/actors/erin/notes/{uuid.uuid4()}",
            "type": "Note",
            "content": "Watched The Movie",
            "movie": {"tmdb_id": self.movie.tmdb_id},
            "rating": 4,
            "review": "Great!",
        }
        payload = {
            "@context": ["https://www.w3.org/ns/activitystreams"],
            "id": f"https://remote/actors/erin/activity/{uuid.uuid4()}",
            "type": "Create",
            "actor": remote_actor.id,
            "object": obj,
        }
        FediRemoteActivity.objects.create(
            remote_actor=remote_actor, ap_id=payload["id"], type="Create", payload=payload
        )
        FediFollowing.objects.create(
            actor=self.actor,
            remote_actor_id=remote_actor.id,
            state=FediFollowing.ACCEPTED,
        )
        self.client.login(username="alice", password="pwd")
        response = self.client.get("/subscribed")
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, "Rated 4.0 out of 5")
        self.assertContains(response, "Great!")



@override_settings(ROOT_URLCONF="moviebuff.urls")
class NoIdentityTests(TestCase):
    """The feed opens for a member who never got an ActivityPub identity.

    One is minted when a profile is saved, and only while ActivityPub is on, so
    a member who joined before it was — or on a server running with it off — has
    none. "/" sends every member here, which makes this the page that opens the
    installed app: it is the last one allowed to fail on a missing row.
    """

    @override_settings(ACTIVITYPUB_ENABLED=False)
    def setUp(self):
        User = get_user_model()
        self.user = User.objects.create_user(username="alice", password="pwd")

    def test_a_member_without_one_has_no_identity_to_read(self):
        self.assertIsNone(getattr(self.user, "fediactor", None))

    def test_the_feed_opens_and_says_it_is_empty(self):
        self.client.login(username="alice", password="pwd")
        response = self.client.get(reverse("subscribed_timeline"))
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, "have not posted anything")

    def test_the_page_that_opens_the_app_is_the_one_that_opens(self):
        self.client.login(username="alice", password="pwd")
        self.assertRedirects(
            self.client.get(reverse("home")), reverse("subscribed_timeline")
        )
