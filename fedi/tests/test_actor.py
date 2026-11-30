import json
from unittest.mock import patch

from django.contrib.auth import get_user_model
from django.test import TestCase, override_settings

from fedi.models import FediInboxActivity
from fedi.tests.fakes import APeer
from notifications.tests.harness import a_member
from users.models import Restriction


@override_settings(
    ACTIVITYPUB_ENABLED=True,
    ACTIVITYPUB_DOMAIN="https://example.com",
    ROOT_URLCONF="moviebuff.urls",
    ALLOWED_HOSTS=["example.com"],
)
class ActorTests(TestCase):
    def test_actor_success(self):
        User = get_user_model()
        user = User.objects.create_user(username="alice", password="pwd")
        profile = user.userprofile
        profile.fedi_enabled = True
        profile.save()

        response = self.client.get(
            "/users/alice",
            HTTP_ACCEPT="application/activity+json",
            HTTP_HOST="example.com",
            HTTP_X_FORWARDED_PROTO="https",
        )
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response["Content-Type"], "application/activity+json")
        data = response.json()
        self.assertEqual(data["id"], "https://example.com/users/alice")
        self.assertEqual(data["type"], "Person")
        self.assertEqual(data["preferredUsername"], "alice")
        self.assertEqual(data["name"], "alice")
        self.assertEqual(data["summary"], "")
        self.assertEqual(data["url"], "https://example.com/users/alice")
        self.assertTrue(data["discoverable"])
        self.assertFalse(data["manuallyApprovesFollowers"])
        self.assertEqual(data["inbox"], "https://example.com/users/alice/inbox")
        self.assertEqual(data["outbox"], "https://example.com/users/alice/outbox")
        self.assertEqual(data["followers"], "https://example.com/users/alice/followers")
        self.assertEqual(data["following"], "https://example.com/users/alice/following")
        self.assertEqual(data["publicKey"]["id"], "https://example.com/users/alice#main-key")
        self.assertEqual(data["publicKey"]["owner"], "https://example.com/users/alice")
        self.assertTrue(data["publicKey"]["publicKeyPem"].startswith("-----BEGIN PUBLIC KEY-----"))
        self.assertEqual(data["endpoints"]["sharedInbox"], "https://example.com/inbox")

    def test_actor_includes_icon(self):
        User = get_user_model()
        user = User.objects.create_user(username="alice", password="pwd")
        profile = user.userprofile
        profile.fedi_enabled = True
        profile.avatar_url = "https://example.com/avatar.jpg"
        profile.save()

        response = self.client.get(
            "/users/alice",
            HTTP_ACCEPT="application/activity+json",
            HTTP_HOST="example.com",
            HTTP_X_FORWARDED_PROTO="https",
        )
        self.assertEqual(response.status_code, 200)
        data = response.json()
        self.assertEqual(data["icon"]["url"], profile.avatar_url)

    def test_actor_html_available_for_non_fedi_enabled(self):
        User = get_user_model()
        user = User.objects.create_user(username="bob", password="pwd")
        profile = user.userprofile
        profile.fedi_enabled = False
        profile.save()
        resp_html = self.client.get("/users/bob", HTTP_HOST="example.com")
        self.assertEqual(resp_html.status_code, 200)
        resp_legacy = self.client.get("/user/bob/", HTTP_HOST="example.com")
        self.assertEqual(resp_legacy.status_code, 200)
        resp_ap = self.client.get(
            "/users/bob",
            HTTP_ACCEPT="application/activity+json",
            HTTP_HOST="example.com",
            HTTP_X_FORWARDED_PROTO="https",
        )
        self.assertEqual(resp_ap.status_code, 404)

    def test_outbox_not_found_for_non_fedi_enabled(self):
        User = get_user_model()
        user = User.objects.create_user(username="carol", password="pwd")
        profile = user.userprofile
        profile.fedi_enabled = False
        profile.save()
        resp_html = self.client.get("/users/carol/outbox", HTTP_HOST="example.com")
        self.assertRedirects(resp_html, "/users/carol?tab=activity")
        resp_ap = self.client.get(
            "/users/carol/outbox",
            HTTP_ACCEPT="application/activity+json",
            HTTP_HOST="example.com",
            HTTP_X_FORWARDED_PROTO="https",
        )
        self.assertEqual(resp_ap.status_code, 404)


@override_settings(
    ACTIVITYPUB_ENABLED=True,
    ACTIVITYPUB_DOMAIN="https://example.com",
    ROOT_URLCONF="moviebuff.urls",
    ALLOWED_HOSTS=["example.com", "testserver"],
)
class AnAccountAskedForInAnotherCaseTests(TestCase):
    """An address naming a member in another case leads to theirs, as WebFinger answers it."""

    @classmethod
    def setUpTestData(cls):
        cls.alice = a_member("Alice")
        cls.key_owner = APeer("https://peer.example/users/bob")

    def test_each_of_their_pages_moves_to_their_spelling_query_kept(self):
        for asked, spelled in (
            ("/users/alice", "/users/Alice"),
            ("/users/ALICE?tab=activity", "/users/Alice?tab=activity"),
            ("/user/alice/", "/user/Alice/"),
            ("/users/alice/outbox?page=1", "/users/Alice/outbox?page=1"),
            ("/users/alice/followers", "/users/Alice/followers"),
            ("/users/alice/following", "/users/Alice/following"),
            ("/users/alice/shelf/wishlist", "/users/Alice/shelf/wishlist"),
        ):
            for method in (self.client.get, self.client.head):
                with self.subTest(asked=asked, method=method.__name__):
                    response = method(asked, headers={"accept": "application/activity+json"})

                    self.assertEqual(response.status_code, 301)
                    self.assertEqual(response["Location"], spelled)

    def test_a_member_hidden_from_others_is_not_confirmed_by_another_spelling(self):
        profile = self.alice.userprofile
        profile.restriction = Restriction.SUSPENDED
        profile.fedi_enabled = False
        profile.save()

        self.assertEqual(self.client.get("/users/alice/outbox").status_code, 404)

    def test_a_name_folded_beyond_ascii_matches_as_the_database_folds_it(self):
        a_member("Straße")

        self.assertEqual(self.client.get("/users/straße")["Location"], "/users/Stra%C3%9Fe")
        self.assertEqual(self.client.get("/users/STRASSE").status_code, 404)

    def test_the_actor_reached_says_its_own_spelling(self):
        response = self.client.get(
            "/users/alice", headers={"accept": "application/activity+json"}, follow=True
        )

        self.assertEqual(response.json()["id"], "https://example.com/users/Alice")
        self.assertEqual(
            response.json()["publicKey"]["id"], "https://example.com/users/Alice#main-key"
        )

    def test_the_exact_spelling_wins_and_two_others_mean_nobody(self):
        a_member("bob")
        a_member("BOB")

        self.assertEqual(self.client.get("/users/bob").status_code, 200)
        self.assertEqual(self.client.get("/users/Bob").status_code, 404)

    def test_a_delivery_is_taken_in_place_for_the_member_it_names(self):
        body = json.dumps(
            {
                "id": f"{self.key_owner.actor_id}#likes/1",
                "type": "Like",
                "actor": self.key_owner.actor_id,
                "object": "https://example.com/notes/x",
            }
        ).encode()
        headers = self.key_owner.delivers("/users/alice/inbox", body)

        with patch("fedi.views.process_inbox_activity.delay"):
            response = self.client.post(
                "/users/alice/inbox",
                body,
                content_type=headers.pop("Content-Type"),
                headers=headers,
            )

        self.assertEqual(response.status_code, 202)
        record = FediInboxActivity.objects.get()
        self.assertEqual((record.actor, record.path), (self.alice.fediactor, "/users/alice/inbox"))

    def test_the_shared_inbox_reaches_a_member_named_in_another_case_once(self):
        body = json.dumps(
            {
                "id": f"{self.key_owner.actor_id}#follows/1",
                "type": "Follow",
                "actor": self.key_owner.actor_id,
                "to": ["https://example.com/users/ALICE"],
                "object": "https://example.com/users/alice",
            }
        ).encode()
        headers = self.key_owner.delivers("/inbox", body)

        with patch("fedi.views.process_inbox_activity.delay"):
            self.client.post(
                "/inbox", body, content_type=headers.pop("Content-Type"), headers=headers
            )

        self.assertEqual(FediInboxActivity.objects.get().actor, self.alice.fediactor)
