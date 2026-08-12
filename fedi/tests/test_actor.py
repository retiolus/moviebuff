from django.contrib.auth import get_user_model
from django.test import TestCase, override_settings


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
        self.assertEqual(
            data["publicKey"]["id"], "https://example.com/users/alice#main-key"
        )
        self.assertEqual(data["publicKey"]["owner"], "https://example.com/users/alice")
        self.assertTrue(
            data["publicKey"]["publicKeyPem"].startswith("-----BEGIN PUBLIC KEY-----")
        )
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
        # A reader asking in a browser is sent to the account's own page, which
        # exists whether or not that account federates.
        resp_html = self.client.get("/users/carol/outbox", HTTP_HOST="example.com")
        self.assertRedirects(resp_html, "/users/carol?tab=activity")
        resp_ap = self.client.get(
            "/users/carol/outbox",
            HTTP_ACCEPT="application/activity+json",
            HTTP_HOST="example.com",
            HTTP_X_FORWARDED_PROTO="https",
        )
        self.assertEqual(resp_ap.status_code, 404)
