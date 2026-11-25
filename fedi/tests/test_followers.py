from django.contrib.auth import get_user_model
from django.test import TestCase, override_settings
from django.utils import timezone

from fedi.models import FediActivity, FediFollower, FediFollowing


@override_settings(
    ACTIVITYPUB_ENABLED=True,
    ACTIVITYPUB_DOMAIN="https://example.com",
    ROOT_URLCONF="moviebuff.urls",
)
class FollowersTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        User = get_user_model()
        cls.user = User.objects.create_user(username="alice", password="pwd")
        profile = cls.user.userprofile
        profile.fedi_enabled = True
        profile.save()
        cls.actor = cls.user.fediactor
        FediFollower.objects.create(
            actor=cls.actor,
            remote_actor_id="https://remote.example/users/bob",
            inbox="https://remote.example/users/bob/inbox",
            state=FediFollower.ACCEPTED,
        )
        FediFollower.objects.create(
            actor=cls.actor,
            remote_actor_id="https://remote.example/users/carol",
            inbox="https://remote.example/users/carol/inbox",
            state=FediFollower.ACCEPTED,
        )
        FediFollowing.objects.create(
            actor=cls.actor,
            remote_actor_id="https://remote.example/users/dave",
            state=FediFollowing.ACCEPTED,
        )
        FediFollowing.objects.create(
            actor=cls.actor,
            remote_actor_id="https://remote.example/users/erin",
            state=FediFollowing.ACCEPTED,
        )

    def test_followers_collection(self):
        response = self.client.get(
            "/users/alice/followers", HTTP_ACCEPT="application/activity+json"
        )
        self.assertEqual(response.status_code, 200)
        data = response.json()
        self.assertEqual(data["type"], "OrderedCollection")
        self.assertEqual(data["totalItems"], 2)
        self.assertEqual(data["first"], "https://example.com/users/alice/followers?page=1")
        self.assertEqual(data["last"], "https://example.com/users/alice/followers?page=1")

    def test_followers_page(self):
        response = self.client.get(
            "/users/alice/followers?page=1", HTTP_ACCEPT="application/activity+json"
        )
        self.assertEqual(response.status_code, 200)
        data = response.json()
        self.assertEqual(data["type"], "OrderedCollectionPage")
        self.assertCountEqual(
            data["orderedItems"],
            [
                "https://remote.example/users/bob",
                "https://remote.example/users/carol",
            ],
        )

    def test_following_collection(self):
        response = self.client.get(
            "/users/alice/following", HTTP_ACCEPT="application/activity+json"
        )
        self.assertEqual(response.status_code, 200)
        data = response.json()
        self.assertEqual(data["type"], "OrderedCollection")
        self.assertEqual(data["totalItems"], 2)
        self.assertEqual(data["first"], "https://example.com/users/alice/following?page=1")
        self.assertEqual(data["last"], "https://example.com/users/alice/following?page=1")

    def test_following_page(self):
        response = self.client.get(
            "/users/alice/following?page=1", HTTP_ACCEPT="application/activity+json"
        )
        self.assertEqual(response.status_code, 200)
        data = response.json()
        self.assertEqual(data["type"], "OrderedCollectionPage")
        self.assertCountEqual(
            data["orderedItems"],
            [
                "https://remote.example/users/dave",
                "https://remote.example/users/erin",
            ],
        )


@override_settings(
    ACTIVITYPUB_ENABLED=True,
    ACTIVITYPUB_DOMAIN="https://example.com",
    ROOT_URLCONF="moviebuff.urls",
)
class CollectionPagesTests(TestCase):
    """Rows written in one go, as an import or a busy minute writes them, share one moment."""

    COUNT = 120

    @classmethod
    def setUpTestData(cls):
        actor = get_user_model().objects.create_user(username="bea", password="pwd").fediactor
        cls.accounts = [f"https://remote.example/users/{n}" for n in range(cls.COUNT)]
        cls.activities = [f"https://example.com/activities/{n}" for n in range(cls.COUNT)]
        FediFollower.objects.bulk_create(
            FediFollower(actor=actor, remote_actor_id=a, inbox=f"{a}/inbox", state="accepted")
            for a in cls.accounts
        )
        FediFollowing.objects.bulk_create(
            FediFollowing(actor=actor, remote_actor_id=a, state="accepted") for a in cls.accounts
        )
        FediActivity.objects.bulk_create(
            FediActivity(
                actor=actor,
                ap_id=ap_id,
                type="Announce",
                payload={"id": ap_id, "type": "Announce"},
                visibility="public",
            )
            for ap_id in cls.activities
        )
        moment = timezone.now()
        for model in (FediFollower, FediFollowing, FediActivity):
            model.objects.update(created_at=moment)

    def test_walking_the_pages_gives_each_item_once(self):
        for collection, expected in (
            ("followers", self.accounts),
            ("following", self.accounts),
            ("outbox", self.activities),
        ):
            with self.subTest(collection=collection):
                walked = []
                for page in range(1, self.COUNT // 10 + 1):
                    response = self.client.get(
                        f"/users/bea/{collection}?page={page}",
                        HTTP_ACCEPT="application/activity+json",
                    )
                    items = response.json()["orderedItems"]
                    walked += [item if isinstance(item, str) else item["id"] for item in items]

                self.assertEqual(sorted(walked), sorted(expected))
